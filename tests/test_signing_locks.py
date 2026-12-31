"""A keychain command must keep the locks even if its parent is killed."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import signing_keychain as signing
sys.path.pop(0)


SLOT = ".cache/satellites/heavy/slot1"
SIGNING = "Library/Caches/twodayslate-ci-signing.lock"


def supervisor(phase):
    run = subprocess.run
    search = []

    def simulate(command, **kwargs):
        if command[-1] != "--security-worker":
            return run(command, **kwargs)
        arguments, _, _ = json.loads(kwargs.pop("input"))
        command = ["/usr/bin/security", *arguments]
        if command[1] == "create-keychain":
            Path(command[-1]).touch()
        if command[1] == "delete-keychain":
            if phase == "archive":
                try:
                    os.kill(int(Path("ready").read_text()), 0)
                except ProcessLookupError:
                    Path("reaped-before-cleanup").touch()
            Path(command[-1]).unlink()
        if command[1] == "list-keychains" and "-s" in command:
            search[:] = command[command.index("-s") + 1:]
            if phase == ("install" if search else "cleanup"):
                # Keep the real subprocess options, substituting only the executable.
                return run([sys.executable, "-B", __file__, "hold"], **kwargs)
        return subprocess.CompletedProcess([], 0, stdout=shlex.join(search))

    with Path(SLOT).open("a") as slot, patch.object(subprocess, "run", simulate):
        fcntl.flock(slot, fcntl.LOCK_EX)
        os.dup2(slot.fileno(), 19)
        command = [sys.executable, "-B", __file__, "archive-child"] if phase == "archive" else ["/usr/bin/true"]
        with patch.object(sys, "argv", [__file__, "--", *command]):
            signing.main()


class SigningSubprocessTests(unittest.TestCase):
    def test_cleanup_retires_only_the_owned_keychain_even_when_security_fails(self):
        for failure in ("list-keychains", "lock-keychain", "delete-keychain", "restore"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                directory = home / "ci-signing-fixture"
                directory.mkdir()
                key = directory / "distribution.keychain-db"
                key.touch()
                search = [str(key), "/other/job"]
                calls = []

                def security(operation, *args, lock_fds):
                    self.assertEqual(lock_fds, (3, 19))
                    if operation == "list-keychains" and "-s" in args:
                        operation = "restore"
                    if operation in ("lock-keychain", "delete-keychain"):
                        self.assertEqual(args, (str(key),))
                    calls.append(operation)
                    if operation == failure:
                        raise RuntimeError(failure)
                    if operation == "delete-keychain":
                        key.unlink()
                    if operation == "restore":
                        search[:] = args[args.index("-s") + 1:]
                    return shlex.join(search)

                with patch.object(signing, "run_security", security), self.assertRaisesRegex(RuntimeError, failure):
                    signing.cleanup(directory, home, (3, 19))
                self.assertEqual(calls[:2], ["lock-keychain", "delete-keychain"])
                self.assertEqual(key.exists(), failure == "delete-keychain")
                self.assertEqual(directory.exists(), failure == "delete-keychain")
                self.assertIn("/other/job", search)
                if failure in ("lock-keychain", "delete-keychain"):
                    self.assertEqual(search, ["/other/job"])

    def test_install_waits_for_search_list_write_when_canceled_during_fork(self):
        # A real child sends cancellation before exec, while the parent is
        # still inside Popen. The delayed write must finish before rollback.
        for sig in signing.CANCELLATION_SIGNALS:
            with self.subTest(signal=sig), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                written = home / "written"
                parent = os.getpid()
                run = subprocess.run
                search = ["/other/job"]
                env = dict(RUNNER_TEMP=tmp, APPSTORE_CERTIFICATES_FILE_BASE64="Zg==",
                           APPSTORE_CERTIFICATES_PASSWORD="fixture", DEV_ID_CERT_P12="Zg==",
                           DEV_ID_CERT_PASSWORD="fixture")

                def before_exec():
                    os.kill(parent, sig)
                    time.sleep(.1)

                def simulate(command, **kwargs):
                    self.assertEqual(command[-1], "--security-worker")
                    arguments, _, _ = json.loads(kwargs.pop("input"))
                    command = ["/usr/bin/security", *arguments]
                    operation = command[1]
                    if operation == "create-keychain":
                        Path(command[-1]).touch()
                    if operation == "list-keychains" and "-s" in command:
                        entries = command[command.index("-s") + 1:]
                        if len(entries) > 1:
                            run(["/usr/bin/touch", str(written)], preexec_fn=before_exec, **kwargs)
                        search[:] = entries
                    if operation == "lock-keychain":
                        self.assertTrue(written.is_file(), "Rollback raced the pending search-list update")
                    if operation == "delete-keychain":
                        Path(command[-1]).unlink()
                    return subprocess.CompletedProcess([], 0, stdout=shlex.join(search))

                old = signal.signal(sig, signing.interrupt)
                try:
                    with patch.object(subprocess, "run", simulate), self.assertRaises(KeyboardInterrupt):
                        with signing.install(env):
                            self.fail("Build started after cancellation")
                finally:
                    signal.signal(sig, old)
                self.assertTrue(written.exists())
                self.assertEqual(search, ["/other/job"])
                self.assertFalse(list(home.glob("ci-signing-*")))

    def test_slow_healthy_commands_get_the_normal_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            tool = home / "security"
            tool.write_text(f"""#!{sys.executable}
from pathlib import Path
import sys, time
op = sys.argv[1]
if op == "list-keychains" and "-s" not in sys.argv:
    time.sleep(1.5)
    print('"/other/job"')
elif op == "create-keychain":
    Path(sys.argv[-1]).touch()
elif op == "import":
    time.sleep(3.25)
elif op == "delete-keychain":
    Path(sys.argv[-1]).unlink()
""")
            tool.chmod(0o700)
            script = home / "signing.py"
            script.write_text(Path(signing.__file__).read_text().replace('"/usr/bin/security"', repr(str(tool))))
            env = dict(HOME=str(home), RUNNER_TEMP=str(home), PATH=os.environ["PATH"],
                       APPSTORE_CERTIFICATES_FILE_BASE64="Zg==", APPSTORE_CERTIFICATES_PASSWORD="fixture",
                       DEV_ID_CERT_P12="Zg==", DEV_ID_CERT_PASSWORD="fixture")
            result = subprocess.run([sys.executable, "-B", script, "--", "/usr/bin/touch", "built"],
                                    cwd=home, env=env, capture_output=True, text=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((home / "built").exists())
            self.assertFalse(list(home.glob("ci-signing-*")))

    def test_stalled_security_is_reaped_before_rollback_or_after_supervisor_loss(self):
        for operation, sig in (("import", signal.SIGTERM), ("import", signal.SIGKILL),
                               ("lock-keychain", signal.SIGTERM), ("import", None)):
            with self.subTest(operation=operation, signal=sig), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                (home / SLOT).parent.mkdir(parents=True)
                # Replace only the absolute executable in an isolated copy.
                # The CLI, both locks and the independent timeout remain real.
                tool = home / "security"
                tool.write_text(f"""#!{sys.executable}
import os, signal, sys, time
from pathlib import Path
op = sys.argv[1]
if op == os.environ["STALL"]:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path("child-pid").write_text(str(os.getpid()))
    Path("ready").touch()
    time.sleep(60)
elif op == "create-keychain":
    Path(sys.argv[-1]).touch()
elif op == "delete-keychain":
    try:
        os.kill(int(Path("child-pid").read_text()), 0)
    except ProcessLookupError:
        Path("reaped-before-delete").touch()
    Path(sys.argv[-1]).unlink()
elif op == "list-keychains":
    print('"/other/job"')
""")
                tool.chmod(0o700)
                script = home / "signing.py"
                source = Path(signing.__file__).read_text().replace('"/usr/bin/security"', repr(str(tool)))
                if sig is None:
                    # Exercise the independent normal timeout without waiting 30 seconds.
                    source = source.replace("SECURITY_TIMEOUT = 30", "SECURITY_TIMEOUT = 2")
                script.write_text(source)
                env = dict(HOME=str(home), RUNNER_TEMP=str(home), PATH=os.environ["PATH"],
                           HEAVY_SLOT_HELD="1", STALL=operation,
                           APPSTORE_CERTIFICATES_FILE_BASE64="Zg==", APPSTORE_CERTIFICATES_PASSWORD="private-fixture",
                           DEV_ID_CERT_P12="Zg==", DEV_ID_CERT_PASSWORD="private-fixture")
                proc = subprocess.Popen(
                    [sys.executable, "-c",
                     "import fcntl,os,sys; f=open(sys.argv[1],'a'); fcntl.flock(f,fcntl.LOCK_EX); "
                     "os.dup2(f.fileno(),19); os.execv(sys.executable,[sys.executable,'-B',sys.argv[2],'--','/usr/bin/true'])",
                     SLOT, script], cwd=home, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 15
                    while not (home / "ready").exists():
                        self.assertIsNone(proc.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(.02)
                    if sig:
                        proc.send_signal(sig)
                    out, err = proc.communicate(timeout=10)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotIn("private-fixture", out + err)
                    if sig != signal.SIGKILL:
                        self.assertIn("timed out", err)
                        self.assertTrue((home / "reaped-before-delete").exists())
                        self.assertFalse(list(home.glob("ci-signing-*")))
                    for name in (SLOT, SIGNING):
                        with (home / name).open() as lock:
                            while True:
                                try:
                                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                    break
                                except BlockingIOError:
                                    self.assertLess(time.monotonic(), deadline)
                                    time.sleep(.02)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int((home / "child-pid").read_text()), 0)
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)

    def test_cancel_drains_stubborn_build_before_retiring_keychain(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            (home / SLOT).parent.mkdir(parents=True)
            env = dict(HOME=str(home), RUNNER_TEMP=str(home), PATH=os.environ["PATH"],
                       HEAVY_SLOT_HELD="1", APPSTORE_CERTIFICATES_FILE_BASE64="Zg==",
                       APPSTORE_CERTIFICATES_PASSWORD="fixture")
            proc = subprocess.Popen([sys.executable, "-B", Path(__file__).resolve(), "archive"],
                                    env=env, cwd=home, start_new_session=True)
            try:
                deadline = time.monotonic() + 60
                while not (home / "ready").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                for name in (SIGNING, SLOT):
                    with (home / name).open() as lock, self.assertRaises(BlockingIOError):
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                proc.send_signal(signal.SIGTERM)
                self.assertEqual(proc.wait(timeout=10), 130)
                self.assertTrue((home / "reaped-before-cleanup").exists())
                self.assertFalse(list(home.glob("ci-signing-*")))
                for name in (SIGNING, SLOT):
                    with (home / name).open() as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)

    def test_search_list_write_keeps_both_locks_after_supervisor_crash(self):
        for phase in ("install", "cleanup"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                home = Path(tmp).resolve()
                (home / SLOT).parent.mkdir(parents=True)
                env = dict(HOME=str(home), RUNNER_TEMP=str(home), PATH=os.environ["PATH"],
                           HEAVY_SLOT_HELD="1", APPSTORE_CERTIFICATES_FILE_BASE64="Zg==",
                           APPSTORE_CERTIFICATES_PASSWORD="fixture", DEV_ID_CERT_P12="Zg==",
                           DEV_ID_CERT_PASSWORD="fixture")
                proc = subprocess.Popen([sys.executable, "-B", Path(__file__).resolve(), phase],
                                        env=env, cwd=home, start_new_session=True)
                try:
                    deadline = time.monotonic() + 10
                    while not (home / "ready").exists() and proc.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue((home / "ready").exists())
                    proc.kill()
                    self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL)
                    for name in (SIGNING, SLOT):
                        with (home / name).open() as lock, self.assertRaises(BlockingIOError, msg=name):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    (home / "finish").touch()
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5)
                    deadline = time.monotonic() + 5
                    for name in (SIGNING, SLOT):
                        with (home / name).open() as lock:
                            while True:
                                try:
                                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                                    break
                                except BlockingIOError:
                                    if time.monotonic() >= deadline:
                                        self.fail(f"{phase} left {name} locked")
                                    time.sleep(.02)


if __name__ == "__main__":
    if sys.argv[1:] == ["hold"]:
        Path("ready").touch()
        deadline = time.monotonic() + 15
        while not Path("finish").exists() and time.monotonic() < deadline:
            time.sleep(.02)
    elif sys.argv[1:] == ["archive-child"]:
        assert not any(name.startswith("APPSTORE_CERTIFICATES_") for name in os.environ)
        assert os.path.samestat(os.fstat(19), Path(SLOT).stat())
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path("ready").write_text(str(os.getpid()))
        time.sleep(20)
    elif sys.argv[1:] in (["install"], ["cleanup"], ["archive"]):
        try:
            supervisor(sys.argv[1])
        except KeyboardInterrupt:
            sys.exit(130)
    else:
        unittest.main()
