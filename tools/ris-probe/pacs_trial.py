"""Start the optional single-patient G3PACS integration test."""
from pathlib import Path
import subprocess
import sys

from pacs_probe import g3_window_classes


def main():
    if sys.argv[1:] not in ([], ["--verify-prior"]):
        print("Usage: pacs_trial.py [--verify-prior]")
        return 2
    targets = []
    g3_window_classes(targets)
    if len(targets) != 1:
        print("STOP expected one visible G3PACS query area")
        return 1
    exe = Path(__file__).resolve().parents[2] / "build" / "ris-probe" / "PacsTrial.exe"
    if sys.argv[1:]:
        return subprocess.run([str(exe), str(targets[0]), "--verify-prior"],
                              stdin=subprocess.DEVNULL, timeout=45).returncode
    return subprocess.run([str(exe), str(targets[0])]).returncode


if __name__ == "__main__":
    sys.exit(main())

