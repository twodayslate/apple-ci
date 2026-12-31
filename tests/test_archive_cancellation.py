"""Exercise the public archive entrypoint through cancellation and lock cleanup."""
import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]

def install_test_satellites(root):
    # Mirror Satellites' inherited slot descriptor on both Linux and macOS.
    satellite = root / "satellites"
    satellite.write_text(textwrap.dedent('''\
        #!/usr/bin/env python3
        import fcntl, os, pathlib, sys
        if sys.argv[1:] == ["--version"]:
            print("satellites 0.3.0")
            sys.exit()
        assert sys.argv[1:3] == ["heavy-slot", "--"] and os.environ["HEAVY_MAX"] == "1"
        folder = pathlib.Path(os.environ["HEAVY_DIR"])
        assert folder == pathlib.Path.home() / ".cache/satellites/heavy"
        folder.mkdir(parents=True)
        with (folder / "slot1").open("a") as slot:
            fcntl.flock(slot, fcntl.LOCK_EX)
            os.dup2(slot.fileno(), 19)
            os.environ["HEAVY_SLOT_HELD"] = "1"
            os.execvp(sys.argv[3], sys.argv[3:])
        '''))
    satellite.chmod(0o700)


class ArchiveCancellationTests(unittest.TestCase):
    def test_action_cancellation_drains_build_before_profile_keychain_and_lock_cleanup(self):
        for queued in ("true", "false"):
            with self.subTest(queued=queued), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                action = root / "actions/archive-testflight"
                tools = root / "tools"
                action.mkdir(parents=True)
                tools.mkdir()
                shutil.copy(ROOT / "actions/archive-testflight/run.sh", action)
                (tools / "ci-heavy.sh").symlink_to(ROOT / "tools/ci-heavy.sh")
                install_test_satellites(root)
                # Substitute only macOS keychain mutations. Exercise the real
                # action shell, queue, signer, cancellation and process-group drain.
                (tools / "signing_keychain.py").write_text(textwrap.dedent('''\
                    import importlib.util, os, pathlib, shutil, sys
                    from contextlib import contextmanager
                    spec = importlib.util.spec_from_file_location('signing', os.environ['SIGNING_TEST_HELPER'])
                    signing = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(signing)
                    root = pathlib.Path(os.environ['RUNNER_TEMP'])
                    real_lock = signing.signing_lock
                    signing.signing_lock = lambda: real_lock(root / 'signing.lock')
                    @contextmanager
                    def install(environment, lock_fds):
                        directory = root / 'ci-signing-owned'
                        directory.mkdir()
                        (directory / 'distribution.keychain-db').touch()
                        try:
                            yield directory
                        finally:
                            assert not (root / 'profile-owned').exists()
                            assert (root / 'child-stopped').exists()
                            shutil.rmtree(directory)
                            (root / 'cleaned').touch()
                    signing.install = install
                    try:
                        signing.main()
                    except KeyboardInterrupt:
                        sys.exit(130)
                    '''))
                (tools / "archive_testflight.py").write_text(textwrap.dedent('''\
                    import os, pathlib, sys
                    def build(keychain, run, mutate):
                        root = pathlib.Path(os.environ['RUNNER_TEMP'])
                        profile = root / 'profile-owned'
                        try:
                            with mutate():
                                profile.touch()
                            run([sys.executable, str(root / 'child.py')])
                        finally:
                            with mutate():
                                assert (root / 'child-stopped').exists()
                                profile.unlink()
                    '''))
                (root / "child.py").write_text(textwrap.dedent('''\
                    import os, pathlib, signal, sys, time
                    root = pathlib.Path(os.environ['RUNNER_TEMP'])
                    def stop(*unused):
                        (root / 'child-stopped').touch()
                        sys.exit(0)
                    signal.signal(signal.SIGTERM, stop)
                    (root / 'child-pid').write_text(str(os.getpid()))
                    (root / 'child-ready').touch()
                    while True:
                        time.sleep(0.1)
                    '''))
                env = dict(os.environ, HOME=str(root), RUNNER_TEMP=str(root),
                           PATH=f"{root}:{os.environ['PATH']}", GITHUB_ACTION_PATH=str(action),
                           APPLE_CI_QUEUE=queued, SIGNING_TEST_HELPER=str(ROOT / "tools/signing_keychain.py"))
                with (root / "step.log").open("w") as log:
                    process = subprocess.Popen(["/bin/bash", "-e", str(action / "run.sh")],
                                               cwd=root, env=env, stdout=log, stderr=log,
                                               start_new_session=True)
                    child = None
                    try:
                        deadline = time.monotonic() + 10
                        while not (root / "child-ready").exists() and process.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.01)
                        self.assertTrue((root / "child-ready").exists(), (root / "step.log").read_text())
                        child = int((root / "child-pid").read_text())
                        locks = [root / "signing.lock"]
                        if queued == "true":
                            locks.append(root / ".cache/satellites/heavy/slot1")
                        for path in locks:
                            with path.open("a") as lock, self.assertRaises(BlockingIOError):
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        process.send_signal(signal.SIGINT)
                        try:
                            process.wait(timeout=7.5)
                        except subprocess.TimeoutExpired:
                            process.terminate()
                            process.wait(timeout=2.5)
                        self.assertEqual(process.returncode, 130, (root / "step.log").read_text())
                        self.assertTrue((root / "cleaned").exists())
                        self.assertFalse((root / "profile-owned").exists())
                        self.assertFalse((root / "ci-signing-owned").exists())
                        for path in locks:
                            with path.open("a") as lock:
                                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    finally:
                        for group in (child, process.pid):
                            if group is not None:
                                try:
                                    os.killpg(group, signal.SIGKILL)
                                except ProcessLookupError:
                                    pass
                        process.wait(timeout=5)

