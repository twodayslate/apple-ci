"""Validate staged App Store profiles, archive, export and verify an iOS IPA."""
from contextlib import ExitStack, nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import uuid
from zipfile import ZipFile


PROFILE_FOLDERS = ("Library/Developer/Xcode/UserData/Provisioning Profiles",
                   "Library/MobileDevice/Provisioning Profiles")


def configuration(environment):
    def setting(name, default=""):
        return environment.get("APPLE_CI_" + name, default)

    project, workspace = setting("PROJECT"), setting("WORKSPACE")
    if bool(project) == bool(workspace):
        raise ValueError("Provide exactly one Xcode project or workspace")
    scheme, number = setting("SCHEME"), setting("BUILD_NUMBER")
    if not scheme or any(c in scheme for c in "\n\r"):
        raise ValueError("Provide an archive scheme")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", number):
        raise ValueError("Invalid build number")
    jobs = setting("JOBS", "2")
    if not re.fullmatch(r"[1-9][0-9]*", jobs):
        raise ValueError("jobs must be a positive integer")
    locked = setting("LOCKED_PACKAGES", "false")
    encryption = setting("ENCRYPTION")
    if locked not in ("true", "false") or encryption not in ("", "true", "false"):
        raise ValueError("Invalid boolean archive input")
    export_options = Path(setting("EXPORT_OPTIONS", "Configuration/TestFlightExportOptions.plist"))
    with export_options.open("rb") as source:
        options = plistlib.load(source)
    mapping, team = options.get("provisioningProfiles"), options.get("teamID")
    if (options.get("method") != "app-store-connect" or options.get("signingStyle") != "manual"
            or options.get("manageAppVersionAndBuildNumber") is not False
            or not isinstance(mapping, dict) or not mapping or not team):
        raise ValueError("Expected manual App Store export options with team and profile names")
    options["provisioningProfiles"] = mapping.copy()
    overrides = json.loads(setting("PROFILE_OVERRIDES", "{}"))
    settings = json.loads(setting("PROFILE_SETTINGS", "{}"))
    groups = json.loads(setting("REQUIRED_APP_GROUPS", "{}"))
    for values in (overrides, settings, groups):
        if not isinstance(values, dict) or set(values) - set(mapping):
            raise ValueError("Profile configuration must use the export options' bundle IDs")
    for bundle, name in overrides.items():
        if name:
            mapping = options["provisioningProfiles"]
            mapping[bundle] = name
    for name in options["provisioningProfiles"].values():
        if not isinstance(name, str) or not name or any(c in name for c in "\n\r$"):
            raise ValueError("Expected a provisioning profile name")
    if any(not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value)
           for value in settings.values()):
        raise ValueError("Invalid xcconfig profile variable")
    if any(not isinstance(value, list) or any(not isinstance(group, str) for group in value)
           for value in groups.values()):
        raise ValueError("Required App Groups must be arrays of identifiers")
    roots = [Path(line).resolve() for line in setting("PROFILE_DIRECTORIES").splitlines() if line.strip()]
    temporary = Path(environment["RUNNER_TEMP"]).resolve()
    if not roots or any(not root.is_relative_to(temporary) or not root.is_dir() for root in roots):
        raise ValueError("Pass isolated profile staging directories inside RUNNER_TEMP")
    return dict(project=project, workspace=workspace, scheme=scheme, number=number, jobs=jobs,
                locked=locked == "true", encryption=encryption, options=options, roots=roots,
                settings=settings, groups=groups,
                signing_config=setting("SIGNING_CONFIG", "Configuration/TestFlightSigning.xcconfig"))


def read_profile(path):
    raw = subprocess.check_output(["/usr/bin/security", "cms", "-D", "-i", str(path)], timeout=30)
    profile = plistlib.loads(raw)
    if uuid.UUID(profile["UUID"]) != uuid.UUID(path.stem):
        raise ValueError("Provisioning profile UUID does not match its filename")
    return profile


def select_profiles(config):
    # Inspect signed contents, never synthesize a source filename from UUID casing.
    # v6 and v7 download layouts are both accepted within isolated staging roots.
    available = []
    for root in config["roots"]:
        for folder in PROFILE_FOLDERS:
            for source in sorted((root / folder).glob("*.mobileprovision")):
                if source.is_symlink():
                    raise ValueError("Refusing a symlinked provisioning profile")
                available.append((source, read_profile(source)))
    result = []
    team = config["options"]["teamID"]
    for bundle, name in config["options"]["provisioningProfiles"].items():
        matches = {}
        for source, profile in available:
            rights = profile.get("Entitlements", {})
            if (profile.get("Name") == name and team in profile.get("TeamIdentifier", [])
                    and any(rights.get("application-identifier") == f"{prefix}.{bundle}"
                            for prefix in profile.get("ApplicationIdentifierPrefix", []))):
                matches.setdefault(str(uuid.UUID(profile["UUID"])), (source, profile))
        if len(matches) != 1:
            raise ValueError(f"Expected one App Store profile named '{name}' for {bundle}; found {len(matches)}")
        source, profile = next(iter(matches.values()))
        rights = profile["Entitlements"]
        expiry = profile.get("ExpirationDate")
        # plistlib's default naive dates represent UTC, independent of runner time.
        if isinstance(expiry, datetime) and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if (not isinstance(expiry, datetime) or expiry <= datetime.now(timezone.utc)
                or rights.get("get-task-allow", False) or "ProvisionedDevices" in profile
                or profile.get("ProvisionsAllDevices", False)):
            raise ValueError(f"Profile is expired or is not an App Store distribution profile for {bundle}")
        if not set(config["groups"].get(bundle, [])).issubset(
                rights.get("com.apple.security.application-groups", [])):
            raise ValueError(f"Profile is missing required App Groups for {bundle}")
        result.append((source, profile))
    return result


def install_profiles(selected, cleanup, mutate):
    home = Path.home()
    destination = home / PROFILE_FOLDERS[0]
    destination.mkdir(parents=True, exist_ok=True)
    for source, profile in selected:
        identifier = str(uuid.UUID(profile["UUID"])).upper()
        data = source.read_bytes()
        installed = [path for folder in PROFILE_FOLDERS
                     for path in (home / folder).glob("*.mobileprovision")
                     if path.stem.upper() == identifier]
        if installed:
            if any(path.is_symlink() or path.read_bytes() != data for path in installed):
                raise ValueError("Different provisioning profile already installed for " + identifier)
            continue
        target = destination / (identifier + ".mobileprovision")
        # Arm rollback before a pending cancellation can interrupt this mutation.
        with mutate():
            with target.open("xb") as output:
                cleanup.callback(target.unlink, missing_ok=True)
                output.write(data)


def verify_ipa(path, config):
    expected = set(config["options"]["provisioningProfiles"])
    with ZipFile(path) as ipa:
        mains = [name for name in ipa.namelist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", name)]
        if len(mains) != 1:
            raise ValueError("Expected one main app in exported IPA")
        app = plistlib.loads(ipa.read(mains[0]))
        if app.get("CFBundleIdentifier") not in expected:
            raise ValueError("Unexpected main app in exported IPA")
        if config["encryption"]:
            value = app.get("ITSAppUsesNonExemptEncryption")
            if not isinstance(value, bool) or str(value).lower() != config["encryption"]:
                raise ValueError("Encryption setting missing or incorrect in exported IPA")
        found = set()
        for name in ipa.namelist():
            if not re.fullmatch(r"Payload/.*\.(?:app|appex)/Info\.plist", name):
                continue
            info = plistlib.loads(ipa.read(name))
            bundle = info.get("CFBundleIdentifier")
            if bundle not in expected or bundle in found:
                raise ValueError("Unexpected or duplicate app bundle in exported IPA")
            if (info.get("CFBundleVersion") != config["number"]
                    or not app.get("CFBundleShortVersionString")
                    or info.get("CFBundleShortVersionString") != app["CFBundleShortVersionString"]):
                raise ValueError(f"Unexpected version in exported {bundle}")
            found.add(bundle)
        if found != expected:
            raise ValueError("Exported IPA is missing configured app bundles")


def build(keychain, run, mutate=nullcontext):
    config = configuration(os.environ)
    selected = select_profiles(config)
    work = Path(tempfile.mkdtemp(prefix="apple-ci-archive-", dir=os.environ["RUNNER_TEMP"]))
    archive, export, options = work / "App.xcarchive", work / "Export", work / "ExportOptions.plist"
    options.write_bytes(plistlib.dumps(config["options"]))
    signing = f'OTHER_CODE_SIGN_FLAGS=--keychain "{keychain}"'
    command = ["xcodebuild", "archive",
               "-project" if config["project"] else "-workspace", config["project"] or config["workspace"],
               "-scheme", config["scheme"], "-configuration", "Release", "-destination", "generic/platform=iOS",
               "-archivePath", str(archive), "-derivedDataPath", str(work / "DerivedData"),
               "-jobs", config["jobs"], "-xcconfig", config["signing_config"], "-skipMacroValidation",
               "CURRENT_PROJECT_VERSION=" + config["number"], signing]
    if config["locked"]:
        command.append("-onlyUsePackageVersionsFromResolvedFile")
    command.extend(f'{setting}={config["options"]["provisioningProfiles"][bundle]}'
                   for bundle, setting in config["settings"].items())
    cleanup = ExitStack()
    try:
        install_profiles(selected, cleanup, mutate)
        run(command)
        run(["xcodebuild", "-exportArchive", "-archivePath", str(archive),
             "-exportOptionsPlist", str(options), "-exportPath", str(export), signing])
    finally:
        with mutate():
            cleanup.close()
    artifacts = list(export.glob("*.ipa"))
    if len(artifacts) != 1:
        raise RuntimeError(f"Expected one IPA, found {len(artifacts)}")
    verify_ipa(artifacts[0], config)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"ipa-path={artifacts[0].resolve()}\n")
