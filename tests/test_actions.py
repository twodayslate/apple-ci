import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import install
sys.path.pop(0)


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()
        (self.workspace / ".github").mkdir()

    def setup_tools(self, **options):
        (self.workspace / ".github/apple-ci.json").write_text(json.dumps(options))
        install.install(self.workspace)

    def test_install_profiles_and_repeat(self):
        for mode in ("guarded", "standalone", "heavy"):
            options = dict(queue=True, simulators=mode, xcode="27.3", signing="developer-id")
            self.setup_tools(**options)
            self.setup_tools(**options)
            folder = ".github/scripts" if mode == "standalone" else "Scripts/CI"
            source = (self.workspace / folder / "simulator_mutation.py").read_text()
            self.assertIn(f'SIMULATOR_MODE = "{mode}"', source)
            compile(source, "worker", "exec")
            self.assertIn('SIGNING_MODE = "developer-id"',
                          (self.workspace / "Scripts/CI/signing_keychain.py").read_text())
            self.assertTrue(os.access(self.workspace / ".github/scripts/ci-heavy.sh", os.X_OK))

    def test_bad_policy_fails_before_install(self):
        for options in ({"queue": True, "xcode": "26$(other)"}, {"queue": True, "simulators": "typo"},
                        {"recovery": True}, {"simulators": "heavy"}, {"unknown": True}):
            with self.assertRaises(ValueError):
                self.setup_tools(**options)
            self.assertFalse((self.workspace / ".github/scripts").exists())

    def test_cannot_overwrite_caller_or_symlink(self):
        (self.workspace / "Scripts/CI").mkdir(parents=True)
        target = self.workspace / "Scripts/CI/testflight_build.py"
        target.write_text("local")
        with self.assertRaises(ValueError):
            self.setup_tools(build_number=True)
        self.assertEqual(target.read_text(), "local")
        target.unlink()
        target.symlink_to(self.workspace / "other")
        with self.assertRaises(ValueError):
            self.setup_tools(build_number=True)
        self.assertFalse((self.workspace / "other").exists())

    def test_upload_waits_and_does_not_override_encryption_by_default(self):
        metadata = (ROOT / "actions/publish-testflight/action.yml").read_text()
        inputs, steps = metadata.split("\nruns:", 1)
        encryption = inputs.split("  uses-non-exempt-encryption:", 1)[1].split("  allow-dispatch:", 1)[0]
        self.assertIn("default: ''", encryption)
        self.assertIn("uses-non-exempt-encryption: ${{ inputs.uses-non-exempt-encryption }}", steps)
        self.assertIn("wait-for-processing: 'true'", steps)
        self.assertIn("backend: appstore-api", steps)
        self.assertIn("release-notes: ${{ inputs.release-notes }}", steps)

    def test_publish_event_and_branch(self):
        for event, ref, manual, allowed in (
            ("push", "refs/heads/master", False, True),
            ("push", "refs/heads/other", True, False),
            ("push", "refs/tags/master", False, False),
            ("workflow_dispatch", "refs/heads/master", True, True),
            ("workflow_dispatch", "refs/heads/master", False, False),
            ("pull_request", "refs/heads/master", True, False),
            ("pull_request_target", "refs/heads/master", True, False),
            ("pull_request", "refs/pull/1/merge", False, False),
        ):
            env = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, DEFAULT_BRANCH="master",
                       ALLOW_DISPATCH=str(manual).lower())
            result = subprocess.run(["bash", ROOT / "actions/publish-testflight/guard.sh"],
                                    env=env, capture_output=True)
            self.assertEqual(result.returncode == 0, allowed, (event, ref, manual))

    def test_toolchain_is_job_local(self):
        developer = self.workspace / "Selected Xcode/Contents/Developer"
        tools = developer / "usr/bin"
        tools.mkdir(parents=True)
        for name, script in [("xcodebuild", 'test "$DEVELOPER_DIR" = "$PREFERRED_DEVELOPER" || exit 9\necho "Xcode 99.1"'),
                             ("swift", "exit 0"), ("python3", "exit 0")]:
            binary = tools / name
            binary.write_text("#!/bin/bash\n" + script + "\n")
            binary.chmod(0o755)
        env_file = self.workspace / "environment"
        path_file = self.workspace / "path"
        env = dict(os.environ, DEVELOPER_DIR="/stale", PREFERRED_DEVELOPER=str(developer),
                   GITHUB_ENV=str(env_file), GITHUB_PATH=str(path_file), EXPECTED_XCODE="99.2")
        command = ["bash", ROOT / "actions/setup-xcode/select.sh"]
        self.assertNotEqual(subprocess.run(command, env=env, capture_output=True).returncode, 0)
        self.assertFalse(env_file.exists())
        self.assertFalse(path_file.exists())
        subprocess.run(command, env=dict(env, EXPECTED_XCODE="99.1"), check=True)
        self.assertEqual(env_file.read_text(), f"DEVELOPER_DIR={developer}\n")
        self.assertEqual(path_file.read_text(), f"{tools}\n")
