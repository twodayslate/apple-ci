"""Recover exact CI devices from completed jobs, with separate GitHub and Mac checks."""
import argparse
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

UUID = r"[0-9A-F]{8}(?:-[0-9A-F]{4}){3}-[0-9A-F]{12}"
HEAVY_SLOT_FD = 19
# Runner identities and the naming policy belong to the caller.
policy = json.loads(Path(__file__).with_name("recovery.json").read_text())
NAME = policy["device_pattern"]
RUNNERS = {(item["id"], item["name"]): item["label"] for item in policy["runners"]}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def parse_timestamp(value, field):
    """Compare GitHub and CoreSimulator instants without assuming the Mac's time zone."""
    require(isinstance(value, str) and re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})", value
    ), f"Missing or invalid {field}.")
    try:
        # Python 3.9 expects an explicit UTC offset.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise RuntimeError(f"Invalid {field}.") from error


def github(path):
    # Read logs only on the hosted proof job. Never print the log or pass a
    # token to the Mac. Recent gh versions filter terminal escapes by default.
    args = ["gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/actions/{path}"]
    if path.endswith("/logs"):
        if b"--allow-escape-sequences" in subprocess.check_output(["gh", "api", "--help"]):
            args.append("--allow-escape-sequences")
        return subprocess.check_output(args, timeout=120).decode(errors="replace")
    return json.loads(subprocess.check_output(args, timeout=60))


def evidence(job_id):
    require(re.fullmatch(r"[1-9][0-9]{0,19}", job_id), "Expected a numeric Actions job ID.")
    job = github(f"jobs/{job_id}")
    run, attempt = job["run_id"], job["run_attempt"]
    require(job["status"] == "completed" and job["name"] == policy["job"] and
            job["runner_name"] and job["conclusion"] in {"failure", "cancelled", "timed_out"},
            "Only completed, unsuccessful simulator jobs qualify.")
    require((job["runner_id"], job["runner_name"]) in RUNNERS, "Unknown recovery runner registration.")
    completed_at = job.get("completed_at")
    parse_timestamp(completed_at, "job completion time")
    workflow = github(f"runs/{run}/attempts/{attempt}")
    require(workflow["status"] == "completed" and workflow["path"] == policy["workflow"],
            "Expected a completed build workflow attempt.")
    log = github(f"jobs/{job_id}/logs")
    source = dict(runner=job["runner_name"], runner_id=job["runner_id"], completed_at=completed_at)
    devices = []
    for item in re.finditer(rf"job-sim: created ({NAME}) \(({UUID})\) on ", log):
        name, logged_run, logged_attempt, udid = item.groups()
        if (logged_run, logged_attempt) != (str(run), str(attempt)):
            continue
        if f"job-sim: teardown failed: {name} ({udid}) was not deleted" in log[item.end():]:
            devices.append(dict(name=name, udid=udid, **source))
    # An interrupted create exits before job-sim can log a normal creation
    # or teardown. Only a confirmed inventory reconciliation emits this line.
    # Older workers appended it directly to the create timeout diagnostic.
    timestamp = r"(?:\d{4}-\d\d-\d\dT[\d:.]+Z\s+)?"
    timeout = r"Timed out after [\d.e+]+s: xcrun simctl create "
    recorded = rf"Recorded interrupted creation ({NAME}) \(({UUID})\) for recovery\."
    marker = rf"^{timestamp}(?P<legacy>{timeout})?{recorded}(?: Satellites job ([a-f0-9]{{16}})\.)?\r?$"
    for item in re.finditer(marker, log, re.MULTILINE):
        legacy, name, logged_run, logged_attempt, udid, owner_job = item.groups()
        if (logged_run, logged_attempt) != (str(run), str(attempt)) or not (legacy or owner_job):
            continue
        devices.append(dict(name=name, udid=udid, interrupted=True, owner_job=owner_job, **source))
    require(devices, f"Job {job_id} has no confirmed retained simulator.")
    return devices


def recovery_label(devices):
    require(devices and len({d["udid"] for d in devices}) == len(devices),
            "Expected distinct recovery devices.")
    runners = {(d["runner_id"], d["runner"]) for d in devices}
    require(len(runners) == 1 and runners <= RUNNERS.keys(), "Expected one known Mac per recovery.")
    require(len({d["name"] for d in devices}) == len(devices), "Conflicting recovery names.")
    return RUNNERS[next(iter(runners))]


def prove_recovery(job_ids, udids=""):
    ids = job_ids.split(",")
    require(1 <= len(ids) <= 10 and all(key.strip() for key in ids),
            "Supply one to ten failed Actions job IDs.")
    devices = [device for key in ids for device in evidence(key.strip())]
    # Validate the entire proof before narrowing it. A retry must not hide
    # duplicate evidence or jobs from different Macs.
    label = recovery_label(devices)
    if udids != "":
        requested = [value.strip().upper() for value in udids.split(",")]
        selected = set(requested)
        require(len(selected) == len(requested) and all(re.fullmatch(UUID, value) for value in selected),
                "Expected distinct, complete simulator UDIDs.")
        require(selected <= {d["udid"] for d in devices},
                "Every requested UDID must have confirmed retention evidence in these jobs.")
        # Keep evidence order stable for the reviewed plan digest.
        devices = [d for d in devices if d["udid"] in selected]
    return {"label": label, "devices": devices}


def load_satellites():
    require(os.environ.get("HEAVY_SLOT_HELD") == "1" and os.path.samestat(
        os.fstat(HEAVY_SLOT_FD), os.stat(Path.home() / ".cache/satellites/heavy/slot1")), "Missing shared slot.")
    require(subprocess.check_output(["satellites", "--version"], text=True).strip() == "satellites 0.3.0",
            "Unexpected Satellites version.")
    from simulator_mutation import satellites_scripts
    sys.path.insert(0, str(satellites_scripts() / "lib"))
    import satlib
    satlib.load_config()
    require(satlib.number("CLEANUP_SIM_IDLE_DAYS", 2, minimum=0.01) >= 2, "Minimum idle time is two days.")
    return satlib


def inventory(udid, name):
    data = json.loads(subprocess.check_output(["xcrun", "simctl", "list", "devices", "--json"], timeout=120))
    require(isinstance(data["devices"], dict) and data["devices"], "Incomplete device inventory.")
    found = [d for devices in data["devices"].values() for d in devices if d["udid"].upper() == udid]
    require(len(found) == 1 and found[0]["name"] == name and found[0]["isAvailable"],
            "Missing, renamed, duplicate or unavailable device.")
    # Some runtimes expose only lastUsedAt. Keep both values in the reviewed plan.
    return {"state": found[0]["state"], "last_boot": found[0].get("lastBootedAt"),
            "last_used": found[0].get("lastUsedAt")}


@contextmanager
def reserve_unit_slot(timeout):
    # Recovery already owns the heavy slot on fd 19. Take the same flock as
    # Satellites on a second descriptor, so a unit job cannot start between
    # the final liveness check and a shutdown. Test jobs never hold both.
    directory = Path.home() / ".cache/satellites/simulator-unit"
    directory.mkdir(mode=0o700, exist_ok=True, parents=True)
    deadline = time.monotonic() + timeout
    with (directory / "slot1").open("a") as handle:
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                require(remaining > 0, "Simulator unit tests are still active. Nothing changed.")
                time.sleep(min(10, remaining))
        # Closing the parent's copy must not unlock an in-flight mutation.
        yield max(0, deadline - time.monotonic()), (HEAVY_SLOT_FD, handle.fileno())


def wait_for_idle(timeout):
    # Older workflows may not use our slot. Only wait for confirmed busy
    # processes. Unknown state and all other guard refusals stop the run.
    deadline = time.monotonic() + timeout
    while True:
        gate = subprocess.run(["satellites", "active-work-gate"], capture_output=True, text=True, timeout=150)
        if gate.returncode == 0:
            return
        require(gate.returncode == 10 and "active_process=" in gate.stdout,
                "The active work gate could not establish an idle runner.")
        require(time.monotonic() < deadline, "The Mac is still busy. Nothing changed.")
        print("Waiting for active builds or tests to exit.", flush=True)
        time.sleep(60)


def check_idle(sat, udid, name):
    # A peer's recorded group alone cannot prove the whole pool has stopped.
    subprocess.run(["satellites", "active-work-gate"], check=True, stdout=subprocess.PIPE, timeout=150)
    records = sat.sim_records()
    target = records.get(udid)
    require(target and target["name"] == name, "Missing or mismatched Satellites ownership record.")
    for record in records.values():
        require(re.fullmatch(r"[1-9]\d*", record["owner_pid"]) and
                re.fullmatch(r"\d+\.\d+", record["owner_start"]) and
                sat.JOB_RE.fullmatch(record["job"]), "Incomplete ownership evidence.")
        require(not sat.owner_alive(record) and not sat.live_job_groups(record["job"]),
                "A controller or registered workload is still active.")
    processes = subprocess.check_output(["ps", "-axww", "-o", "command="], text=True,
                                        errors="replace", timeout=60).splitlines()
    require(processes, "No process inventory.")
    for line in processes:
        # A booted simulator has its own launchd even after every client exits.
        if line.strip() == f"launchd_sim {sat.DEVICES}/{udid}/data/var/run/launchd_bootstrap.plist":
            continue
        require(udid not in line.upper() and name not in line and not re.search(
            r"(?:^|/)(?:xcodebuild|xctest|XCTestAgent|simctl|run-simulator-job\.py|locked-job-sim\.py|test-ios\.sh|simulator_mutation\.py)(?:\s|$)", line),
            "A simulator client, build or test may still be active.")
    require(udid not in sat.current_protected() and sat.read_sim_record(udid) == target,
            "Device is protected or ownership changed.")
    return target


def snapshot(sat, device):
    udid, name = device["udid"], device["name"]
    require(device["runner"] == os.environ["RUNNER_NAME"], "Wrong runner for this job.")
    require(re.fullmatch(UUID, udid) and re.fullmatch(NAME, name), "Invalid CI device identity.")
    observed = inventory(udid, name)
    require(observed["state"] in ("Booted", "Shutdown"), "Device state is transitional or unknown.")
    # A simulator may have been reused before the very first dry run.
    # The digest alone only detects changes after that inspection.
    completed = parse_timestamp(device.get("completed_at"), "job completion time")
    activity = [observed[key] for key in ("last_boot", "last_used") if observed.get(key) is not None]
    if device.get("interrupted"):
        require(observed["state"] == "Shutdown", "Interrupted allocation is no longer shut down.")
        require(not activity, "Interrupted allocation shows subsequent activity.")
    else:
        require(activity, "Cannot verify the simulator's last activity.")
        for value in activity:
            require(parse_timestamp(value, "simulator activity time") <= completed,
                    "Simulator shows activity after the failed job ended. Preserving device.")
    owner = check_idle(sat, udid, name)
    if device.get("interrupted"):
        require(not device.get("owner_job") or owner["job"] == device["owner_job"],
                "Interrupted allocation belongs to a different Satellites job.")
    require(inventory(udid, name) == observed, "Device changed during inspection.")
    return dict(device=device, owner=dict(owner), **observed)


def inspect_batch(sat, devices):
    plan = []
    for device in devices:
        entry = snapshot(sat, device)
        if entry["state"] == "Booted":
            print(f'{device["name"]} ({device["udid"]}) eligible for exact shutdown.', flush=True)
        else:
            # Let Satellites verify whole-tree idle time, open files and protection.
            subprocess.run(["satellites", "job-sim", "delete", device["udid"], "--dry-run"],
                           check=True, timeout=600)
        plan.append(entry)
    return plan


def fingerprint(plan):
    # A separate workflow dispatch must match the state and ownership reviewed
    # by the operator. The digest is a comparison value, not an access token.
    data = json.dumps(plan, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def run_mutation(command, lock_fds, timeout):
    # Let the current operation finish on cancellation. If Actions kills the
    # supervisor outright, the child still holds both locks until it exits.
    stopping = []
    handlers = {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            handlers[sig] = signal.signal(sig, lambda received, _frame: stopping.append(received))
        if not stopping:
            subprocess.run(command, check=True, timeout=timeout, start_new_session=True, pass_fds=lock_fds)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    if stopping:
        raise SystemExit(128 + stopping[0])


def apply_plan(sat, plan, reviewed, lock_fds):
    require(fingerprint(plan) == reviewed, "Recovery plan differs from the reviewed dry run.")
    time.sleep(2)
    for entry in plan:
        device = entry["device"]
        udid, name = device["udid"], device["name"]
        require(snapshot(sat, device) == entry, "Device or owner changed after inspection.")
        # Never switch a reviewed deletion into a shutdown or vice versa.
        if entry["state"] == "Booted":
            worker = Path(__file__).with_name("simulator_mutation.py")
            run_mutation([sys.executable, "-B", str(worker), "120", json.dumps(lock_fds), "null",
                          "xcrun", "simctl", "shutdown", udid], lock_fds, timeout=None)
            require(inventory(udid, name)["state"] == "Shutdown", "Could not confirm shutdown.")
            print(f"{udid} shut down. Retained for the two-day idle check.")
        else:
            # Use the same installation as the ownership checks. The adapter
            # passes both slots through job-sim to the actual simctl process.
            # The mutation worker enforces the controller's timeout even after controller loss.
            controller = Path(sat.__file__).resolve().parents[1] / "job-sim"
            adapter = Path(__file__).with_name("locked-simulator-delete.py")
            run_mutation([sys.executable, "-B", str(adapter), str(controller), str(lock_fds[1]),
                          "delete", udid, "--apply"], lock_fds, timeout=None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prove", help="Comma-separated failed Actions job IDs")
    parser.add_argument("--udids", help="Exact comma-separated subset of the devices proven by --prove")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--wait", type=int, default=0, help="Seconds to wait for other builds before inspection")
    args = parser.parse_args()
    if args.prove is not None:
        require(not args.apply, "Cannot apply recovery on the proof host.")
        print(json.dumps(prove_recovery(args.prove, args.udids or "")))
        return
    require(args.udids is None, "Device selection requires --prove.")
    devices = json.loads(os.environ["RECOVERY_DEVICES"])
    recovery_label(devices)
    reviewed = os.environ.get("RECOVERY_PLAN", "").strip()
    if args.apply:
        require(re.fullmatch("[a-f0-9]{64}", reviewed), "Supply the plan digest from the reviewed dry run.")
    sat = load_satellites()
    with reserve_unit_slot(args.wait) as (remaining, lock_fds):
        wait_for_idle(remaining)
        plan = inspect_batch(sat, devices)
        if args.apply:
            apply_plan(sat, plan, reviewed, lock_fds)
        else:
            print(f"Reviewed plan digest: {fingerprint(plan)}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit(f"Recovery stopped: {error}")
