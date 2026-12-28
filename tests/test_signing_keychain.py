import base64
from contextlib import ExitStack, contextmanager, nullcontext
import fcntl
import importlib.util
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import Mock, patch


SPEC = importlib.util.spec_from_file_location(
    "signing_keychain", Path(__file__).resolve().parents[1] / "tools/signing_keychain.py"
)
signing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(signing)


class SigningKeychainTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.environment = {
            "RUNNER_TEMP": str(self.root),
            "APPSTORE_CERTIFICATES_FILE_BASE64": base64.b64encode(b"certificate").decode(),
            "APPSTORE_CERTIFICATES_PASSWORD": "certificate-password",
        }
        self.original = [str(self.root / "login.keychain-db"), str(self.root / "signing_temp.keychain")]
        self.search_list = self.original.copy()
        self.fail_import = False
        self.addCleanup(patch.stopall)
        patch.object(signing, "signing_lock", return_value=nullcontext(4)).start()
        patch.object(signing, "run_security", side_effect=self.security).start()
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)

    def install(self):
        return self.resources.enter_context(signing.install(self.environment))

    def security(self, *arguments, lock_fds=()):
        operation = arguments[0]
        if operation == "list-keychains":
            if "-s" in arguments:
                self.search_list = list(arguments[arguments.index("-s") + 1:])
            return "\n".join(shlex.quote(entry) for entry in self.search_list)
        if operation == "create-keychain":
            Path(arguments[-1]).touch()
            self.search_list.append(arguments[-1])
        elif operation == "delete-keychain":
            Path(arguments[-1]).unlink()
            self.search_list = [entry for entry in self.search_list if entry != arguments[-1]]
        elif operation == "import":
            self.assertEqual(Path(arguments[1]).stat().st_mode & 0o777, 0o600)
            if self.fail_import:
                raise RuntimeError("Import failed")
        return ""

    def test_install_preserves_existing_keychains_and_removes_certificate_file(self):
        directory = self.install()
        self.assertEqual(self.search_list[1:], self.original)
        self.assertTrue((directory / "distribution.keychain-db").exists())
        self.assertFalse((directory / "distribution.p12").exists())
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_signed_command_holds_lock_through_build_and_cleanup_and_hides_credentials(self):
        locked = False

        @contextmanager
        def lock():
            nonlocal locked
            locked = True
            try:
                yield 4
                self.assertEqual(self.search_list, self.original)
                self.assertFalse(list(self.root.glob("ci-signing-*")))
            finally:
                locked = False

        def command(arguments, environment, lock_fds):
            self.assertEqual(lock_fds, (4,))
            self.assertTrue(locked)
            self.assertEqual(arguments, ["build", "archive"])
            self.assertNotIn("APPSTORE_CERTIFICATES_FILE_BASE64", environment)
            self.assertNotIn("APPSTORE_CERTIFICATES_PASSWORD", environment)
            self.assertTrue(Path(environment["CI_SIGNING_KEYCHAIN"]).exists())
            self.assertIn(environment["CI_SIGNING_KEYCHAIN"], self.search_list)

        with patch.object(signing, "signing_lock", side_effect=lock), \
                patch.object(signing, "run_command", side_effect=command):
            signing.run_signed(["build", "archive"], self.environment)
        self.assertFalse(locked)

    def test_wrong_slot_descriptor_rejected_before_signing(self):
        slot = self.root / ".cache/satellites/heavy/slot1"
        slot.parent.mkdir(parents=True)
        slot.touch()
        with patch.object(Path, "home", return_value=self.root), \
                patch.object(os, "fstat", return_value=self.root.stat()), \
                patch.object(signing, "install") as install:
            with self.assertRaisesRegex(RuntimeError, "heavy slot"):
                signing.run_signed(["build"], dict(self.environment, HEAVY_SLOT_HELD="1"))
            install.assert_not_called()

    def test_build_failure_and_cancellation_remove_only_own_signing_resources(self):
        for error in (RuntimeError("Build failed"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with patch.object(signing, "run_command", side_effect=error):
                    with self.assertRaises(type(error)):
                        signing.run_signed(["build"], self.environment)
                self.assertEqual(self.search_list, self.original)
                self.assertFalse(list(self.root.glob("ci-signing-*")))

    def test_failed_process_creation_cleans_keychain_without_draining_an_unowned_group(self):
        with patch.object(signing.subprocess, "Popen", side_effect=OSError("Launch failed")), \
                patch.object(signing, "drain_process_group") as drain:
            with self.assertRaisesRegex(OSError, "Launch failed"):
                signing.run_signed(["build"], self.environment)
        drain.assert_not_called()
        self.assertEqual(self.search_list, self.original)
        self.assertFalse(list(self.root.glob("ci-signing-*")))

    def test_certificate_removal_failure_and_cancellation_roll_back_before_unlock(self):
        real_unlink = Path.unlink
        real_cleanup = signing.cleanup
        for failure in ("io", signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(failure=failure):
                locked = False
                injected = False
                released = []

                @contextmanager
                def lock():
                    nonlocal locked
                    locked = True
                    try:
                        yield
                    finally:
                        released.append((self.search_list.copy(), list(self.root.glob("ci-signing-*"))))
                        locked = False

                def cleanup(directory, runner_temp, lock_fds):
                    self.assertTrue(locked, "Installation rollback released the signing lock")
                    real_cleanup(directory, runner_temp, lock_fds)

                def unlink(path, *arguments, **keywords):
                    nonlocal injected
                    if path.name == "distribution.p12" and path.exists() and not injected:
                        injected = True
                        self.assertTrue((path.parent / "distribution.keychain-db").exists())
                        if failure == "io":
                            raise OSError("Certificate removal failed")
                        os.kill(os.getpid(), failure)
                        self.fail("Cancellation did not interrupt certificate removal")
                    return real_unlink(path, *arguments, **keywords)

                handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
                try:
                    for sig in handlers:
                        signal.signal(sig, signing.interrupt)
                    with patch.object(signing, "signing_lock", side_effect=lock), \
                            patch.object(signing, "cleanup", side_effect=cleanup) as rollback, \
                            patch.object(Path, "unlink", new=unlink), \
                            patch.object(signing, "run_command") as build:
                        error = OSError if failure == "io" else KeyboardInterrupt
                        with self.assertRaises(error):
                            signing.run_signed(["build"], self.environment)
                        self.assertTrue(injected, "Certificate removal was not exercised")
                        build.assert_not_called()
                        rollback.assert_called_once()
                    self.assertEqual(released, [(self.original, [])])
                    self.assertFalse(list(self.root.glob("ci-signing-*")))
                finally:
                    for sig, handler in handlers.items():
                        signal.signal(sig, handler)
                    # Drain fixture resources even when the negative control fails.
                    for directory in self.root.glob("ci-signing-*"):
                        real_cleanup(directory, str(self.root))

    def test_failed_keychain_rollback_still_removes_certificate_file(self):
        real_security = self.security

        def security(*arguments, lock_fds=()):
            if arguments[0] == "delete-keychain":
                raise RuntimeError("Keychain rollback failed")
            return real_security(*arguments)

        self.fail_import = True
        try:
            with patch.object(signing, "run_security", side_effect=security), \
                    patch.object(signing, "run_command") as build:
                with self.assertRaisesRegex(RuntimeError, "Keychain rollback failed"):
                    signing.run_signed(["build"], self.environment)
                build.assert_not_called()
            directories = list(self.root.glob("ci-signing-*"))
            self.assertEqual(len(directories), 1, "The failed rollback must remain observable")
            self.assertTrue((directories[0] / "distribution.keychain-db").exists())
            self.assertFalse((directories[0] / "distribution.p12").exists())
        finally:
            for directory in self.root.glob("ci-signing-*"):
                signing.cleanup(directory, str(self.root))

    def test_overlapping_jobs_keep_each_others_keychains_during_cleanup(self):
        first = self.install()
        second = self.install()
        self.assertNotEqual(first, second)
        signing.cleanup(first, self.root)
        self.assertIn(str(second / "distribution.keychain-db"), self.search_list)
        self.assertTrue((second / "distribution.keychain-db").exists())
        self.assertEqual(self.search_list[1:], self.original)
        signing.cleanup(second, self.root)
        self.assertEqual(self.search_list, self.original)

    def test_cleanup_preserves_keychains_added_after_install(self):
        directory = self.install()
        other = str(self.root / "new-other-job.keychain-db")
        self.search_list.append(other)
        signing.cleanup(directory, self.root)
        self.assertEqual(self.search_list, [*self.original, other])
        self.assertFalse(directory.exists())

    def test_cleanup_can_run_again_after_partial_failure_cleanup(self):
        directory = self.install()
        signing.cleanup(directory, self.root)
        signing.cleanup(directory, self.root)
        self.assertEqual(self.search_list, self.original)

    def test_failed_import_cleans_partial_install_without_touching_other_jobs(self):
        first = self.install()
        retained = self.search_list.copy()
        self.fail_import = True
        with self.assertRaisesRegex(RuntimeError, "Import failed"):
            self.install()
        self.assertEqual(self.search_list, retained)
        self.assertEqual(list(self.root.glob("ci-signing-*")), [first])

    def test_invalid_certificate_does_not_create_signing_resources(self):
        self.environment["APPSTORE_CERTIFICATES_FILE_BASE64"] = "invalid!"
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.search_list, self.original)
        self.assertFalse(list(self.root.glob("ci-signing-*")))

    def test_cleanup_rejects_unrelated_directory(self):
        unrelated = self.root / "private_keys"
        unrelated.mkdir()
        sentinel = unrelated / "keep.p8"
        sentinel.write_text("unrelated credentials")
        with self.assertRaises(ValueError):
            signing.cleanup(unrelated, self.root)
        self.assertTrue(sentinel.exists())
        self.assertEqual(self.search_list, self.original)


class SigningLockTests(unittest.TestCase):
    def test_another_process_waits_for_shared_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock = root / "signing.lock"
            ready = root / "ready"
            acquired = root / "acquired"
            code = """
import importlib.util, pathlib, sys
spec = importlib.util.spec_from_file_location('signing', sys.argv[1])
signing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(signing)
pathlib.Path(sys.argv[3]).touch()
with signing.signing_lock(pathlib.Path(sys.argv[2])):
    pathlib.Path(sys.argv[4]).touch()
"""
            with signing.signing_lock(lock):
                process = subprocess.Popen(
                    [sys.executable, "-c", code, str(SPEC.origin), str(lock), str(ready), str(acquired)]
                )
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists(), "Child process did not start")
                    time.sleep(0.1)
                    self.assertFalse(acquired.exists(), "Another process bypassed the signing lock")
                except BaseException:
                    process.kill()
                    process.wait()
                    raise
            self.assertEqual(process.wait(timeout=5), 0)
            self.assertTrue(acquired.exists())
