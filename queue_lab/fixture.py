"""Fixed workloads. No shell, command input, project data or network."""

import os
import subprocess
import sys
import time
from pathlib import Path


def main(mode):
    if mode == "tree":
        child = [sys.executable, "-I", "-B", "-S", __file__, "hold"]
        return subprocess.run(child, timeout=25).returncode
    Path("pid").write_text(str(os.getpid()), encoding="ascii")
    Path("ready").touch()
    if mode == "pass":
        return 0
    if mode == "fail":
        return 7
    if mode == "hold":
        deadline = time.monotonic() + 20  # Independent failsafe, not the queue timeout.
        while not Path("release").exists():
            if time.monotonic() >= deadline:
                return 99
            time.sleep(0.01)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
