"""Install caller-selected tools at stable paths for CI, local tests and subprocesses."""
import json
import os
from pathlib import Path
import re
import tempfile

ROOT = Path(__file__).resolve().parent
MARK = "# Installed by twodayslate/apple-ci. Edit the source package to change this file."
CI = Path("Scripts/CI")
QUEUE = Path(".github/scripts")


def tools(config):
    unknown = set(config) - {"queue", "xcode", "simulators", "guard_prefix", "recovery",
                             "signing", "archive", "cloudkit", "build_number"}
    if unknown:
        raise ValueError(f"Unknown apple-ci options: {sorted(unknown)}")
    for key in ("queue", "recovery", "archive", "cloudkit", "build_number"):
        if type(config.get(key, False)) is not bool:
            raise ValueError(f"{key} must be a boolean")
    if config.get("queue"):
        pin = config.get("xcode", "")
        if pin != "" and not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,2}", pin):
            raise ValueError("Invalid Xcode version")
        yield QUEUE / "ci-heavy.sh", {"xcode_pin": pin}
    mode = config.get("simulators")
    if mode is not None:
        if mode not in ("guarded", "standalone", "heavy") or not config.get("queue"):
            raise ValueError("Specify a simulator mode and enable the queue")
        prefix = config.get("guard_prefix", "APPLE_CI")
        if not re.fullmatch("[A-Z][A-Z_0-9]*", prefix):
            raise ValueError("Invalid guard variable prefix")
        target = QUEUE if mode == "standalone" else CI
        yield target / "simulator_mutation.py", {"SIMULATOR_MODE": mode, "GUARD_PREFIX": prefix}
        yield target / "locked-job-sim.py", {}
    if config.get("recovery"):
        if mode not in ("heavy", "guarded"):
            raise ValueError("Recovery requires a guarded pool or heavy-only simulator")
        yield CI / "recover-simulators.py", {}
        yield CI / "locked-simulator-delete.py", {}
    if "signing" in config:
        profile = config["signing"]
        if profile not in ("command", "python", "developer-id") or not config.get("queue"):
            raise ValueError("Specify a signing mode and enable the queue")
        yield CI / "signing_keychain.py", {"SIGNING_MODE": profile}
    if config.get("archive"):
        yield CI / "build-testflight.sh", {}
    if config.get("cloudkit"):
        yield CI / "check-cloudkit-schema.py", {}
        yield CI / "deploy-cloudkit-schema.py", {}
    if config.get("build_number"):
        yield CI / "testflight_build.py", {}


def render(path, values):
    # Bind validated literals at installation. A detached worker must enforce
    # the original policy even when copied into a different process or folder.
    source = (ROOT / "tools" / path.name).read_text()
    for key, value in values.items():
        separator = "=" if path.suffix == ".sh" else " = "
        prefix = key + separator
        source, count = re.subn(rf'^{prefix}"[^"]*"$', prefix + json.dumps(value),
                                source, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Missing or ambiguous {key} in {path}")
    position = source.index("\n") + 1 if source.startswith("#!") else 0
    return source[:position] + MARK + "\n" + source[position:]


def install(workspace):
    workspace = workspace.resolve()
    config = json.loads((workspace / ".github/apple-ci.json").read_text())
    if config.get("recovery") and not (workspace / CI / "recovery.json").is_file():
        raise ValueError("Missing local recovery policy")
    for path, values in list(tools(config)):
        target = workspace / path
        if target.is_symlink() or target.parent.resolve() != target.parent:
            raise ValueError(f"Refusing symlink at {path}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and MARK not in target.read_text().splitlines()[:2]:
            raise ValueError(f"Refusing to replace a local file at {path}")
        content = render(path, values)
        with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as tmp:
            tmp.write(content)
        os.chmod(tmp.name, 0o755 if path.suffix == ".sh" else 0o644)
        os.replace(tmp.name, target)
        print(f"Installed {path}")


if __name__ == "__main__":
    install(Path.cwd())
