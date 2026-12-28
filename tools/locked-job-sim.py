"""Run Satellites 0.3.0 with the queue slot inherited by device mutations."""
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import sys

from simulator_mutation import SIMULATOR_MODE, satellites_scripts, watch


SLOT_FD = 19


def main(arguments):
    if os.environ.get("HEAVY_SLOT_HELD") != "1":
        raise SystemExit("Expected a Satellites queue slot.")
    slot = Path.home() / ".cache/satellites/heavy/slot1"
    descriptor = os.fstat(SLOT_FD)
    if SIMULATOR_MODE == "heavy" and not os.path.samestat(descriptor, slot.stat()):
        raise SystemExit("Expected the shared Satellites heavy slot.")
    loader = SourceFileLoader("job_sim", str(satellites_scripts() / "job-sim"))
    job_sim = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(job_sim)
    watch(job_sim, (SLOT_FD,))
    return job_sim.main(["run", *arguments])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
