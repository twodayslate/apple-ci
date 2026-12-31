#!/usr/bin/env python3
"""Manage one job's signing keychain without replacing shared runner state."""

import argparse
import base64
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time


# Leave time for keychain cleanup within Actions' cancellation escalation.
TERMINATION_GRACE_SECONDS = 1
CANCELLATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# Satellites 0.3.0 keeps its slot flock open across exec on this descriptor.
HEAVY_SLOT_FD = 19


@contextmanager
def defer_interruptions():
    """Finish shutdown before honoring another cancellation signal."""
    interrupted = False

    def defer(_signal, _frame):
        nonlocal interrupted
        interrupted = True

    handlers = {sig: signal.getsignal(sig) for sig in CANCELLATION_SIGNALS}
    try:
        for sig in handlers:
            signal.signal(sig, defer)
        yield
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    if interrupted:
        raise KeyboardInterrupt


@contextmanager
def signing_lock(lock_file=None):
    # Shared across projects from certificate import through signing cleanup.
    lock_file = lock_file or Path.home() / "Library/Caches/twodayslate-ci-signing.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open("a") as handle:
        os.chmod(lock_file, 0o600)
        fcntl.flock(handle, fcntl.LOCK_EX)
        # Close only our copy. An explicit unlock would also unlock the build's copy.
        yield handle.fileno()


# A busy Mac needs time for successful commands. Shorten the deadline only
# when Actions cancels or the supervisor exits, leaving time for rollback.
SECURITY_TIMEOUT = 30
CANCEL_SETUP_TIMEOUT = 3
CANCEL_CLEANUP_TIMEOUT = 1.25
_cancel_reader = None


@contextmanager
def watch_cancellation():
    # The supervisor is the sole writer. Python writes a byte for a handled
    # signal even while we defer it. EOF means the supervisor was killed.
    # Leave the pipe unread so later rollback commands see cancellation too.
    global _cancel_reader
    reader, writer = os.pipe()
    try:
        os.set_blocking(writer, False)
        previous = signal.set_wakeup_fd(writer, warn_on_full_buffer=False)
        _cancel_reader = reader
        try:
            yield
        finally:
            _cancel_reader = None
            signal.set_wakeup_fd(previous)
    finally:
        os.close(writer)
        os.close(reader)


def security_worker():
    arguments, lock_fds, cancellation = json.load(sys.stdin)
    grace = (CANCEL_CLEANUP_TIMEOUT if arguments[0] in
             {"lock-keychain", "delete-keychain", "list-keychains"} else CANCEL_SETUP_TIMEOUT)
    with subprocess.Popen(["/usr/bin/security", *arguments], stdin=subprocess.DEVNULL,
                          pass_fds=lock_fds) as child:
        deadline = time.monotonic() + SECURITY_TIMEOUT
        while True:
            if cancellation is not None and select.select([cancellation], [], [], 0)[0]:
                deadline = min(deadline, time.monotonic() + grace)
                cancellation = None  # Repeated signals cannot extend the grace period.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                child.kill()
                child.wait()
                return 124  # Never print TimeoutExpired, which includes the password arguments.
            try:
                return child.wait(timeout=min(remaining, 0.1) if cancellation is not None else remaining)
            except subprocess.TimeoutExpired:
                continue


def run_security(*arguments, lock_fds=()):
    operation = arguments[0]
    worker_fds = lock_fds if _cancel_reader is None else (*lock_fds, _cancel_reader)
    result = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--security-worker"],
        input=json.dumps([arguments, lock_fds, _cancel_reader]), capture_output=True, text=True,
        start_new_session=True, pass_fds=worker_fds,
    )
    if result.returncode == 124:
        raise RuntimeError(f"security {operation} timed out")
    if result.returncode:
        raise RuntimeError(f"security {operation} failed (exit {result.returncode})")
    return result.stdout


def keychain_search_list(lock_fds=()):
    return shlex.split(run_security("list-keychains", "-d", "user", lock_fds=lock_fds))


def same_path(first, second):
    return Path(first).resolve() == Path(second).resolve()


def cleanup(directory, runner_temp, lock_fds=()):
    directory = Path(directory).resolve()
    if directory.parent != Path(runner_temp).resolve() or not directory.name.startswith("ci-signing-"):
        raise ValueError("Refusing to clean a directory outside this job's signing resources")
    keychain = directory / "distribution.keychain-db"
    # Retire our signing identity even if the search list cannot be read.
    # If deletion itself fails, retain the locked file for diagnosis.
    try:
        if keychain.exists():
            try:
                run_security("lock-keychain", str(keychain), lock_fds=lock_fds)
            finally:
                run_security("delete-keychain", str(keychain), lock_fds=lock_fds)
    finally:
        try:
            # Remove only our entry, preserving concurrent additions. Deletion
            # may already have removed it from the current search list.
            current = keychain_search_list(lock_fds)
            retained = [entry for entry in current if not same_path(entry, keychain)]
            if retained != current:
                run_security("list-keychains", "-d", "user", "-s", *retained, lock_fds=lock_fds)
        finally:
            if directory.exists() and not keychain.exists():
                shutil.rmtree(directory)


@contextmanager
def install(environment, lock_fds=()):
    def security(*arguments):
        # Cancellation during fork/exec must wait for the mutation to finish
        # before rollback can touch the same keychain and search list.
        with defer_interruptions():
            return run_security(*arguments, lock_fds=lock_fds)

    runner_temp = environment["RUNNER_TEMP"]
    certificate = base64.b64decode(
        "".join(environment["APPSTORE_CERTIFICATES_FILE_BASE64"].split()), validate=True
    )
    certificate_password = environment["APPSTORE_CERTIFICATES_PASSWORD"]
    directory = None
    try:
        # Arm cleanup before creating resources or handing them to the build.
        with defer_interruptions():
            directory = Path(tempfile.mkdtemp(prefix="ci-signing-", dir=runner_temp))
        keychain = directory / "distribution.keychain-db"
        certificate_file = directory / "distribution.p12"
        certificate_file.touch(mode=0o600)
        certificate_file.write_bytes(certificate)
        password = secrets.token_urlsafe(32)
        with defer_interruptions():
            original = keychain_search_list(lock_fds)
        security("create-keychain", "-p", password, str(keychain))
        security("set-keychain-settings", "-lut", "21600", str(keychain))
        security("unlock-keychain", "-p", password, str(keychain))
        security(
            "import", str(certificate_file), "-k", str(keychain), "-f", "pkcs12",
            "-P", certificate_password, "-T", "/usr/bin/codesign", "-T", "/usr/bin/security",
        )
        certificate_file.unlink(missing_ok=True)
        security(
            "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:",
            "-s", "-k", password, str(keychain),
        )
        security("list-keychains", "-d", "user", "-s", str(keychain), *original)
        yield directory
    finally:
        if directory is not None:
            with defer_interruptions():
                try:
                    cleanup(directory, runner_temp, lock_fds)
                finally:
                    # Retire the certificate even if keychain rollback fails.
                    (directory / "distribution.p12").unlink(missing_ok=True)
                print("Removed this job's signing keychain and temporary files.", flush=True)


def process_group_running(process):
    process.poll()  # Reap the leader without mistaking its exit for group exit.
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS can report EPERM while an exiting group has only zombies.
        # A state read must still establish whether any live members remain.
        pass
    # Orphaned zombies can retain a group ID on Linux, but cannot use a keychain.
    # Inspect state only; command lines could contain signing credentials.
    try:
        states = subprocess.run(
            ["/bin/ps", "-axo", "pgid=,stat="], capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        # A failed state read cannot establish that the group has stopped.
        return True
    return any(
        group == str(process.pid) and not state.startswith("Z")
        for group, state in (line.split() for line in states.splitlines() if line.strip())
    )


def drain_process_group(process):
    signal_error = None
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    except PermissionError as error:
        if process_group_running(process):
            signal_error = error
    deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
    while process_group_running(process) and time.monotonic() < deadline:
        time.sleep(0.01)
    # A denied signal is not evidence of exit. Keep ownership while retrying
    # KILL, including when process state is temporarily unavailable.
    while process_group_running(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as error:
            if process_group_running(process):
                signal_error = error
        time.sleep(0.01)
    process.wait()
    if signal_error is not None:
        # Report the failure only after cleanup can safely retire the keychain.
        raise signal_error


def run_command(command, environment, lock_fds):
    # Keep Xcode and its children alive only while their keychain exists.
    process = None
    try:
        # Popen can be interrupted after spawning but before returning a handle.
        # Register ownership before a pending cancellation enters shutdown.
        with defer_interruptions():
            # Keep both locks with the pipeline even if this supervisor is killed.
            process = subprocess.Popen(
                command, env=environment, start_new_session=True, pass_fds=lock_fds
            )
        result = process.wait()
        if result:
            raise RuntimeError(f"Signed build command failed with exit code {result}")
    finally:
        if process is not None:
            with defer_interruptions():
                drain_process_group(process)


SIGNING_MODE = "command"


def run_signed(command, environment, archive=False):
    print("Waiting for the shared runner's signing lock.", flush=True)
    with signing_lock() as signing_fd, watch_cancellation():
        lock_fds = (signing_fd,)
        if "HEAVY_SLOT_HELD" in environment:
            slot = Path.home() / ".cache/satellites/heavy/slot1"
            if environment["HEAVY_SLOT_HELD"] != "1" or not os.path.samestat(
                os.fstat(HEAVY_SLOT_FD), slot.stat()
            ):
                raise RuntimeError("Expected the shared Satellites heavy slot")
            lock_fds += (HEAVY_SLOT_FD,)
        with install(environment, lock_fds) as directory:
            child_environment = dict(environment)
            child_environment.pop("APPSTORE_CERTIFICATES_FILE_BASE64", None)
            child_environment.pop("APPSTORE_CERTIFICATES_PASSWORD", None)
            child_environment["CI_SIGNING_KEYCHAIN"] = str(directory / "distribution.keychain-db")
            if archive:
                import archive_testflight
                log = Path(".build/testflight-archive.log").resolve()
                log.parent.mkdir(parents=True, exist_ok=True)
                log.write_text("")
                def archive_command(args):
                    run_command(["bash", "-o", "pipefail", "-c",
                                 'log=$1; shift; "$@" 2>&1 | tee -a "$log"',
                                 "apple-ci-archive", str(log), *args], child_environment, lock_fds)
                archive_testflight.build(directory / "distribution.keychain-db",
                                         archive_command, defer_interruptions)
            elif SIGNING_MODE == "python":
                # Keep app-specific profile handling in the caller.
                import testflight
                testflight.build(directory / "distribution.keychain-db",
                                 lambda args: run_command(args, child_environment, lock_fds))
            else:
                run_command(command, child_environment, lock_fds)


def interrupt(_signal, _frame):
    raise KeyboardInterrupt


def main():
    command = []
    archive = sys.argv[1:] == ["--archive"]
    if SIGNING_MODE != "python" and not archive:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("command", nargs=argparse.REMAINDER)
        command = parser.parse_args().command
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            parser.error("Provide the archive/export command after --")
    elif SIGNING_MODE == "python" and not archive and os.environ.get("HEAVY_SLOT_HELD") != "1":
        raise RuntimeError("Expected the shared Satellites heavy slot")
    # Background shell launches can inherit SIG_IGN for SIGINT.
    for sig in CANCELLATION_SIGNALS:
        signal.signal(sig, interrupt)
    environment = dict(os.environ)
    for key in ("APPSTORE_CERTIFICATES_FILE_BASE64", "APPSTORE_CERTIFICATES_PASSWORD",
                "DEV_ID_CERT_P12", "DEV_ID_CERT_PASSWORD"):
        os.environ.pop(key, None)
    if SIGNING_MODE == "developer-id":
        environment["APPSTORE_CERTIFICATES_FILE_BASE64"] = environment.pop("DEV_ID_CERT_P12")
        environment["APPSTORE_CERTIFICATES_PASSWORD"] = environment.pop("DEV_ID_CERT_PASSWORD")
    run_signed(command, environment, archive=archive)


if __name__ == "__main__":
    if sys.argv[1:] == ["--security-worker"]:
        sys.exit(security_worker())
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError) as error:
        print(f"Signing keychain error: {error}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
