"""Run Satellites 0.3.0's guarded deletion with both slots inherited by simctl."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import sys

from simulator_mutation import watch


def main(controller, unit_fd, udid):
    slots = Path.home() / ".cache/satellites"
    for fd, queue in ((19, "heavy"), (unit_fd, "simulator-unit")):
        if not os.path.samestat(os.fstat(fd), (slots / queue / "slot1").stat()):
            raise SystemExit(f"Missing inherited {queue} slot.")

    # The pinned job-sim CLI is a Python script without a .py extension.
    # Keep its checks, including the second idle check immediately before
    # deletion. The mutation has an independent deadline in this dedicated child.
    loader = SourceFileLoader("job_sim", controller)
    job_sim = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(job_sim)

    watch(job_sim, (19, unit_fd), delete_only=udid)
    return job_sim.main(["delete", udid, "--apply"])


if __name__ == "__main__":
    # Keep "delete <UDID>" together so Satellites recognizes its own request
    # during the open-file and process scan.
    if len(sys.argv) != 6 or sys.argv[3] != "delete" or sys.argv[5] != "--apply":
        raise SystemExit("Expected a single guarded deletion from recover-simulators.py.")
    sys.exit(main(sys.argv[1], int(sys.argv[2]), sys.argv[4]))
