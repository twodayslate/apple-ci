from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("archive_testflight", ROOT / "tools/archive_testflight.py")
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="archive fixture ")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.staging = self.root / "download"
        self.staging.mkdir()
        self.installed = self.home / archive.PROFILE_FOLDERS[0]
        self.installed.mkdir(parents=True)
        self.output = self.root / "output"
        self.bundle = "com.example.app"
        self.extension = self.bundle + ".Share"
        self.profiles = {self.bundle: "App Store", self.extension: "Share Store"}
        self.options = self.root / "export.plist"
        self.options.write_bytes(plistlib.dumps(dict(
            method="app-store-connect", signingStyle="manual", teamID="TEAM",
            manageAppVersionAndBuildNumber=False, provisioningProfiles=self.profiles,
        )))
        environment = dict(HOME=str(self.home), RUNNER_TEMP=str(self.root), GITHUB_OUTPUT=str(self.output),
                           APPLE_CI_PROJECT="App.xcodeproj", APPLE_CI_SCHEME="App",
                           APPLE_CI_BUILD_NUMBER="2026.42", APPLE_CI_EXPORT_OPTIONS=str(self.options),
                           APPLE_CI_PROFILE_DIRECTORIES=str(self.staging), APPLE_CI_LOCKED_PACKAGES="true",
                           APPLE_CI_ENCRYPTION="false", APPLE_CI_JOBS="2",
                           APPLE_CI_REQUIRED_APP_GROUPS=json.dumps({self.bundle: ["group.example"]}),
                           APPLE_CI_PROFILE_SETTINGS=json.dumps({self.bundle: "PROFILE_App"}))
        env = patch.dict(os.environ, environment, clear=True)
        env.start()
        self.addCleanup(env.stop)
        decoder = patch.object(archive.subprocess, "check_output", side_effect=lambda args, timeout: Path(args[-1]).read_bytes())
        decoder.start()
        self.addCleanup(decoder.stop)
        self.sources = {}
        for bundle, name in self.profiles.items():
            self.sources[bundle] = self.make_profile(bundle, name)

    def make_profile(self, bundle, name, folder=0):
        identifier = str(uuid.uuid4())
        path = self.staging / archive.PROFILE_FOLDERS[folder] / (identifier + ".mobileprovision")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(plistlib.dumps(dict(
            UUID=identifier.upper(), Name=name, TeamIdentifier=["TEAM"],
            ApplicationIdentifierPrefix=["TEAM"],
            ExpirationDate=datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=30),
            Entitlements={"application-identifier": "TEAM." + bundle,
                          "com.apple.security.application-groups": ["group.example"]},
        )))
        return path

    def change_profile(self, bundle, edit):
        path = self.sources[bundle]
        data = plistlib.loads(path.read_bytes())
        edit(data)
        path.write_bytes(plistlib.dumps(data))

    def make_ipa(self, path, *, share_build="2026.42", encryption=False, omit_share=False):
        with ZipFile(path, "w") as ipa:
            app = dict(CFBundleIdentifier=self.bundle, CFBundleVersion="2026.42", CFBundleShortVersionString="1.2")
            if encryption is not None:
                app["ITSAppUsesNonExemptEncryption"] = encryption
            ipa.writestr("Payload/App.app/Info.plist", plistlib.dumps(app))
            if not omit_share:
                share = dict(app, CFBundleIdentifier=self.extension, CFBundleVersion=share_build)
                ipa.writestr("Payload/App.app/PlugIns/Share.appex/Info.plist", plistlib.dumps(share))

    def test_modern_lowercase_profiles_archive_export_verify_and_preserve_owner_profile(self):
        source = self.sources[self.bundle]
        owner = self.installed / source.name
        owner.write_bytes(source.read_bytes())
        calls = []

        def run(args):
            calls.append(args)
            self.assertEqual(len(list(self.installed.glob("*.mobileprovision"))), 2)
            if "-exportArchive" in args:
                export_options = plistlib.loads(Path(args[args.index("-exportOptionsPlist") + 1]).read_bytes())
                self.assertEqual(export_options["provisioningProfiles"], self.profiles)
                self.assertFalse(export_options["manageAppVersionAndBuildNumber"])
                export = Path(args[args.index("-exportPath") + 1])
                export.mkdir()
                self.make_ipa(export / "App.ipa")

        archive.build(self.root / "distribution.keychain-db", run)
        self.assertEqual(len(calls), 2)
        self.assertIn("-onlyUsePackageVersionsFromResolvedFile", calls[0])
        self.assertIn("CURRENT_PROJECT_VERSION=2026.42", calls[0])
        self.assertIn("PROFILE_App=App Store", calls[0])
        self.assertEqual(calls[0][calls[0].index("-jobs") + 1], "2")
        self.assertEqual(list(self.installed.iterdir()), [owner])
        self.assertTrue(Path(self.output.read_text().strip().split("=", 1)[1]).is_file())

    def test_legacy_download_layout_and_explicit_profile_override(self):
        self.sources[self.bundle].unlink()
        self.make_profile(self.bundle, "Replacement", folder=1)
        os.environ["APPLE_CI_PROFILE_OVERRIDES"] = json.dumps({self.bundle: "Replacement"})
        config = archive.configuration(os.environ)
        self.assertEqual(len(archive.select_profiles(config)), 2)
        self.assertEqual(config["options"]["provisioningProfiles"][self.bundle], "Replacement")

    def test_workspace_and_optional_package_resolution(self):
        os.environ.pop("APPLE_CI_PROJECT")
        os.environ["APPLE_CI_WORKSPACE"] = "App.xcworkspace"
        os.environ["APPLE_CI_LOCKED_PACKAGES"] = "false"
        config = archive.configuration(os.environ)
        self.assertEqual(config["workspace"], "App.xcworkspace")
        self.assertFalse(config["locked"])

    def test_app_id_prefix_can_differ_from_team_id(self):
        for bundle in self.profiles:
            self.change_profile(bundle, lambda p: p.update(
                ApplicationIdentifierPrefix=["OLDPREFIX1"],
                Entitlements=dict(p["Entitlements"], **{
                    "application-identifier": "OLDPREFIX1." + bundle,
                }),
            ))
        self.assertEqual(len(archive.select_profiles(archive.configuration(os.environ))), 2)

    def test_app_id_must_match_a_declared_prefix_and_bundle(self):
        original = self.sources[self.bundle].read_bytes()
        edits = [lambda p: p.pop("ApplicationIdentifierPrefix"),
                 lambda p: p.update(ApplicationIdentifierPrefix=["OTHER"]),
                 lambda p: p["Entitlements"].update({"application-identifier": "TEAM.other"})]
        for edit in edits:
            with self.subTest(edit=edit):
                self.change_profile(self.bundle, edit)
                with self.assertRaisesRegex(ValueError, "found 0"):
                    archive.select_profiles(archive.configuration(os.environ))
                self.sources[self.bundle].write_bytes(original)

    @unittest.skipUnless(hasattr(time, "tzset"), "Requires time.tzset")
    def test_expiry_uses_utc_in_eastern_and_western_timezones(self):
        try:
            for zone in ("Pacific/Honolulu", "Asia/Tokyo"):
                for hours in (-1, 1):
                    with self.subTest(zone=zone, hours=hours), patch.dict(os.environ, TZ=zone):
                        time.tzset()
                        expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=hours)
                        self.change_profile(self.bundle, lambda p: p.update(ExpirationDate=expiry))
                        config = archive.configuration(os.environ)
                        if hours < 0:
                            with self.assertRaisesRegex(ValueError, "expired"):
                                archive.select_profiles(config)
                        else:
                            self.assertEqual(len(archive.select_profiles(config)), 2)
        finally:
            time.tzset()

    def test_ambiguous_missing_wrong_team_expired_and_development_profiles_fail(self):
        original = self.sources[self.bundle].read_bytes()
        edits = [lambda p: p.update(TeamIdentifier=["OTHER"]),
                 lambda p: p.update(ExpirationDate=datetime(2000, 1, 1)),
                 lambda p: p.update(ProvisionedDevices=["device"]),
                 lambda p: p["Entitlements"].update({"get-task-allow": True}),
                 lambda p: p["Entitlements"].update({"application-identifier": "TEAM.other"}),
                 lambda p: p["Entitlements"].pop("com.apple.security.application-groups")]
        for edit in edits:
            with self.subTest(edit=edit):
                self.change_profile(self.bundle, edit)
                with self.assertRaises(ValueError):
                    archive.build(self.root / "keychain", lambda _: self.fail("must not archive"))
                self.sources[self.bundle].write_bytes(original)
                self.assertFalse(list(self.installed.iterdir()))
                self.assertFalse(self.output.exists())
        extra = self.make_profile(self.bundle, self.profiles[self.bundle])
        with self.assertRaisesRegex(ValueError, "found 2"):
            archive.select_profiles(archive.configuration(os.environ))
        extra.unlink()
        self.sources[self.bundle].unlink()
        with self.assertRaisesRegex(ValueError, "found 0"):
            archive.select_profiles(archive.configuration(os.environ))

    def test_failure_cancellation_and_partial_install_remove_only_owned_profiles(self):
        unrelated = self.installed / "unrelated.mobileprovision"
        unrelated.write_text("owner profile")
        for error in (RuntimeError("archive failed"), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)):
                    archive.build(self.root / "keychain", lambda _: (_ for _ in ()).throw(error))
                self.assertEqual(list(self.installed.iterdir()), [unrelated])
                self.assertFalse(self.output.exists())
        source = self.sources[self.extension]
        conflicting = self.installed / source.name.upper().replace(".MOBILEPROVISION", ".mobileprovision")
        conflicting.write_text("existing different profile")
        with self.assertRaisesRegex(ValueError, "already installed"):
            archive.build(self.root / "keychain", lambda _: self.fail("must not archive"))
        self.assertEqual(set(self.installed.iterdir()), {unrelated, conflicting})

    def test_mismatched_uuids_and_untrusted_staging_rejected(self):
        self.change_profile(self.bundle, lambda p: p.update(UUID=str(uuid.uuid4())))
        with self.assertRaisesRegex(ValueError, "UUID"):
            archive.select_profiles(archive.configuration(os.environ))
        os.environ["APPLE_CI_PROFILE_DIRECTORIES"] = "/"
        with self.assertRaisesRegex(ValueError, "RUNNER_TEMP"):
            archive.configuration(os.environ)

    def test_invalid_project_options_and_profile_settings_rejected(self):
        for key, value in (("WORKSPACE", "duplicate.xcworkspace"), ("JOBS", "0"),
                           ("BUILD_NUMBER", "1\nother=value"), ("LOCKED_PACKAGES", "yes"),
                           ("PROFILE_SETTINGS", json.dumps({self.bundle: "$(bad)"})),
                           ("PROFILE_OVERRIDES", '{"unknown":"Profile"}')):
            with self.subTest(key=key), patch.dict(os.environ, {"APPLE_CI_" + key: value}):
                with self.assertRaises(ValueError):
                    archive.configuration(os.environ)

    def test_missing_extensions_stale_versions_and_wrong_encryption_block_output(self):
        path = self.root / "App.ipa"
        for kwargs in (dict(share_build="9"), dict(omit_share=True), dict(encryption=None),
                       dict(encryption="false"), dict(encryption=True)):
            with self.subTest(kwargs=kwargs):
                self.make_ipa(path, **kwargs)
                with self.assertRaises(ValueError):
                    archive.verify_ipa(path, archive.configuration(os.environ))

    def test_watch_app_and_extension_versions_are_verified(self):
        config = archive.configuration(os.environ)
        config["options"]["provisioningProfiles"]["com.example.app.watch"] = "Watch Store"
        path = self.root / "Watch.ipa"
        self.make_ipa(path)
        with ZipFile(path, "a") as ipa:
            ipa.writestr("Payload/App.app/Watch/Watch.app/Info.plist", plistlib.dumps(dict(
                CFBundleIdentifier="com.example.app.watch", CFBundleVersion="2026.42",
                CFBundleShortVersionString="1.2")))
        archive.verify_ipa(path, config)
