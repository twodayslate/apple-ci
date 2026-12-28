"""Bound one device mutation independently of the Satellites controller."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time


# The installer binds this policy to the worker so controller loss cannot change it.
SIMULATOR_MODE = "guarded"
GUARD_PREFIX = "APPLE_CI"


def satellites_scripts():
    # The Homebrew bin wrapper exports SATELLITES_ROOT only to its children.
    # An adapter launched directly from Python can see just the wrapper path.
    configured = os.environ.get("SATELLITES_ROOT")
    if configured:
        root = Path(configured)
    else:
        binary = shutil.which("satellites")
        if not binary:
            raise SystemExit("Cannot find Satellites on PATH")
        root = Path(binary).resolve().parents[1]
        if (root / "libexec/scripts/job-sim").is_file():
            root /= "libexec"
    scripts = root / "scripts"
    if (not (scripts / "job-sim").is_file() or not (scripts / "lib/satlib.py").is_file()
            or (root / "VERSION").read_text().strip() != "0.3.0"):
        raise SystemExit("Expected Satellites 0.3.0 scripts and library")
    return scripts


def execute(command, timeout, locks):
    # Own a private group. On expiry the unreaped leader still reserves
    # the group id, even if a descendant holds the output pipe open.
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, start_new_session=True,
                          pass_fds=locks) as child:
        try:
            out, err = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            return 124, "", f"Timed out after {timeout:g}s: {' '.join(command[:3])}"
        return child.returncode, out, err


def save(folder, name, contents):
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
    with os.fdopen(fd, "w") as stream:
        stream.write(contents)
        stream.flush()
        os.fsync(stream.fileno())


def reconcile(intent, timeout, locks):
    # A timed-out create may have committed without returning its UDID.
    # Never adopt an existing, renamed, booted or ambiguous device.
    status, out, _ = execute(["xcrun", "simctl", "list", "--json", "devices"], timeout, locks)
    if status:
        return None
    devices = [(runtime, dev) for runtime, group in json.loads(out)["devices"].items() for dev in group]
    matches = [(runtime, dev) for runtime, dev in devices if dev["name"] == intent["name"]]
    if len(matches) != 1:
        return None
    runtime, device = matches[0]
    udid = device["udid"].upper()
    if (runtime == intent["runtime"] and device.get("deviceTypeIdentifier") == intent["type"]
            and device.get("state") == "Shutdown" and device.get("isAvailable") is True
            and sum(d["udid"].upper() == udid for _, d in devices) == 1):
        return udid
    return None


def create(command, timeout, locks, intent):
    sys.path.insert(0, intent["lib"])
    import satlib

    if (not satlib.JOB_RE.fullmatch(intent["job"]) or intent["job"] != os.environ.get("SATELLITES_JOB_ID")
            or not re.fullmatch(r"[A-Za-z0-9._-]+", intent["name"])):
        sys.exit("Missing or invalid Satellites owner")
    os.makedirs(satlib.SIMS_DIR, mode=0o700, exist_ok=True)
    folder = satlib._sims()  # Satellites rejects symlinks anywhere in this path.
    pending = "." + intent["job"].split(".")[-1] + ".creating"
    try:
        save(folder, pending, json.dumps(intent))
        status, out, err = execute(command, timeout, locks)
        udid = out.strip().upper()
        if status or not satlib.UUID_RE.fullmatch(udid):
            # A reconciled device is recorded for guarded recovery only.
            # Never turn an unsuccessful command into a usable allocation.
            status = status or 1
            udid = reconcile(intent, timeout, locks)
        if (not udid or not satlib.UUID_RE.fullmatch(udid) or udid in intent["before"]
                or udid in satlib.current_protected()):
            return 1, "", f"{err} Unconfirmed creation. Retained {pending} for inspection."

        # Commit the exact job and original controller identity BEFORE replying.
        # A broken pipe after controller death must never lose ownership.
        record = dict(udid=udid, **{key: intent[key] for key in
                                   ("name", "created", "job", "owner_pid", "owner_start")})
        temporary = pending + ".record"
        save(folder, temporary, "".join(f"{k}={v}\n" for k, v in record.items()))
        try:
            os.link(temporary, udid, src_dir_fd=folder, dst_dir_fd=folder)
        except FileExistsError:
            return 1, "", f"Existing record for {udid}. Retained {pending} for inspection."
        finally:
            os.unlink(temporary, dir_fd=folder)
        os.unlink(pending, dir_fd=folder)
        if status:
            # Emit evidence only after the exclusive ownership record is published.
            err += (f"\nRecorded interrupted creation {intent['name']} ({udid}) for recovery."
                    f" Satellites job {intent['job']}.")
        return status, out, err
    finally:
        os.close(folder)


def command_for(command, timeout, locks, intent=None):
    return [sys.executable, "-B", str(Path(__file__).resolve()), str(timeout),
            json.dumps(locks), json.dumps(intent), *command]


def teardown_command(command, locks):
    # Only guarded manual recovery reserves both slots and has no pool.
    if len(locks) == 2:
        slots = Path.home() / ".cache/satellites"
        for fd, queue in zip(locks, ("heavy", "simulator-unit")):
            if not os.path.samestat(os.fstat(fd), (slots / queue / "slot1").stat()):
                raise SystemExit(f"Missing recovery slot for {queue}. Preserving device.")
        return command
    if SIMULATOR_MODE in ("standalone", "heavy"):
        return command
    lock = Path(os.environ.get(GUARD_PREFIX + "_WORKLOAD_LOCK", ""))
    guard = lock.parent / "bin/xcrun"
    if (not lock.is_absolute() or not lock.is_file() or not guard.is_file()
            or not os.environ.get(GUARD_PREFIX + "_REAL_XCRUN") or not os.environ.get(GUARD_PREFIX + "_TEARDOWN_REQUEST")):
        raise SystemExit("Missing simulator teardown guard or workload evidence. Preserving device.")
    # The pool can vanish after this check. Never search PATH for a replacement.
    return [sys.executable, "-B", str(guard), *command[1:]]


def watch(job_sim, locks, delete_only=None):
    original = job_sim.run_err

    def run(command, timeout):
        if delete_only and command not in (["xcrun", "simctl", "list", "--json", "devices"],
                                            ["xcrun", "simctl", "delete", delete_only]):
            raise SystemExit("Unexpected recovery command")
        if command[:2] != ["xcrun", "simctl"] or command[2] not in ("create", "shutdown", "delete"):
            return original(command, timeout)
        intent = None
        if command[2] == "create":
            sat = job_sim.satlib
            owner = sat.proc_info(os.getpid())
            job = os.environ["SATELLITES_JOB_ID"]
            before = job_sim.devices()
            if not owner or not sat.JOB_RE.fullmatch(job) or any(name == command[3] for name, _ in before.values()):
                raise SystemExit("Cannot prove distinct simulator ownership before creation")
            intent = dict(lib=str(Path(sat.__file__).parent), owner_pid=owner.pid,
                          owner_start=f"{owner.start[0]}.{owner.start[1]}", created=int(time.time()),
                          job=job, name=command[3], type=command[4], runtime=command[5], before=list(before))
        result = subprocess.run(command_for(command, timeout, locks, intent), pass_fds=locks,
                                capture_output=True, text=True, start_new_session=True)
        if intent and result.returncode:
            raise SystemExit(result.stderr.strip() or "Simulator creation failed. Check pending ownership.")
        if result.returncode and result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        return result.returncode, result.stdout, result.stderr.strip()

    job_sim.run_err = run


if __name__ == "__main__":
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: None)
    seconds, fds, creation = float(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
    args = sys.argv[4:]
    if (not math.isfinite(seconds) or seconds < 1 or os.environ.get("HEAVY_SLOT_HELD") != "1"
            or 19 not in fds):
        sys.exit("Expected a bounded operation under a Satellites queue slot")
    if len(fds) not in (1, 2) or fds[0] != 19:
        sys.exit("Unexpected simulator queue descriptors")
    for fd, queue in zip(fds, ("heavy", "simulator-unit")):
        os.fstat(fd)
        if SIMULATOR_MODE == "heavy" or len(fds) == 2:
            slot = Path.home() / ".cache/satellites" / queue / "slot1"
            if not os.path.samestat(os.fstat(fd), slot.stat()):
                sys.exit(f"Missing inherited {queue} slot")
    if args[:2] != ["xcrun", "simctl"] or len(args) < 4:
        sys.exit("Expected a simulator mutation")
    if (args[2] == "create" and creation and
            args[3:] == [creation["name"], creation["type"], creation["runtime"]]):
        code, output, error = create(args, seconds, fds, creation)
    elif (args[2] in ("shutdown", "delete") and len(args) == 4 and creation is None
          and re.fullmatch(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", args[3])):
        code, output, error = execute(teardown_command(args, fds), seconds, fds)
    else:
        sys.exit("Expected one simulator matching the requested operation")
    sys.stdout.write(output)
    sys.stderr.write(error)
    sys.exit(code)
