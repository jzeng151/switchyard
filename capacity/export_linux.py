"""Print one Linux capacity sample. Standalone: also runs via python3 -I -B -."""

import json
import os
from pathlib import Path
import re
import stat
import sys
import time


def read_proc(path: Path, limit: int) -> bytes:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit or (data and not data.endswith(b"\n")):
        raise ValueError
    return data


def available_ram() -> int:
    info = read_proc(Path("/proc/meminfo"), 65536)
    (entry,) = (line for line in info.splitlines() if line.startswith(b"MemAvailable:"))
    label, value, unit = entry.split()
    if label != b"MemAvailable:" or unit != b"kB" or not value.isdigit():
        raise ValueError
    if len(value) > 20:
        raise ValueError
    ram = int(value) * 1024
    if not 0 <= ram < 2**63:
        raise ValueError
    return ram


def cpu_ticks() -> tuple[int, ...]:
    with Path("/proc/stat").open("rb") as source:
        line = source.readline(512)
    name, *fields = line.split()
    if name != b"cpu" or not line.endswith(b"\n") or len(fields) != 10:
        raise ValueError
    if not all(value.isdigit() and len(value) <= 20 for value in fields):
        raise ValueError
    # guest and guest_nice are already included in user and nice.
    return tuple(int(value) for value in fields[:8])


def cpu_percent() -> float | None:
    try:
        first = cpu_ticks()
        time.sleep(0.2)
        delta = [b - a for a, b in zip(first, cpu_ticks())]
    except (OSError, ValueError):
        return None
    total = sum(delta)
    if not total or min(delta) < 0:
        return None
    idle = delta[3] + delta[4]  # idle + iowait
    return round(100 * (total - idle) / total, 1)


# Never infer "free" by skipping a line we don't understand. The lock table
# uses hexadecimal device numbers but decimal inodes. An arrow marks a waiter.
LOCK_ROW = re.compile(
    rb"\d+:\s+(?P<waiting>(?:->\s+)*)"
    rb"(?P<kind>FLOCK|POSIX|OFDLCK)\s+ADVISORY\s+(?P<mode>READ|WRITE)\s+-?\d+\s+"
    rb"(?P<major>[0-9a-fA-F]{1,8}):(?P<minor>[0-9a-fA-F]{1,8}):(?P<inode>\d{1,20})"
    rb"\s+(?P<start>\d+)\s+(?P<end>EOF|\d+)"
)


def lock_state(table: bytes, info: os.stat_result) -> bool | None:
    identity = os.major(info.st_dev), os.minor(info.st_dev), info.st_ino
    state = False
    for line in table.splitlines():
        row = LOCK_ROW.fullmatch(line)
        if not row:
            return None
        key = int(row["major"], 16), int(row["minor"], 16), int(row["inode"])
        if key != identity:
            # Btrfs may report a different device for the subvolume than
            # for the superblock. An inode-only hit can't prove free or busy.
            if key[2] == info.st_ino:
                state = None
            continue
        if (
            not row["waiting"]
            and row["kind"] == b"FLOCK"
            and row["mode"] == b"WRITE"
            and row["start"] == b"0"
            and row["end"] == b"EOF"
        ):
            return True
        state = None  # A waiter, shared holder or other lock isn't proof of idle.
    return state


def heavy_busy() -> bool | None:
    """Observe the wrapper in the local procfs view, without opening its lock."""
    try:
        directory = Path.home() / "agent-work"
        if not directory.is_absolute() or not stat.S_ISDIR(directory.lstat().st_mode):
            return None
        lock = directory / "lock"
        info = lock.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        source = Path("/proc/locks")
        view = source.lstat()
        if not stat.S_ISREG(view.st_mode) or view.st_dev != source.parent.stat().st_dev:
            return None
        table = read_proc(source, 256 * 1024)
        if not os.path.samestat(info, lock.lstat()):
            return None
        return lock_state(table, info)
    except (OSError, RuntimeError, ValueError):
        return None


def main() -> int:
    try:
        if sys.platform != "linux" or len(sys.argv) != 1:
            raise ValueError
        cpus = os.cpu_count()
        if cpus is None or not 0 < cpus <= 65536:
            raise ValueError
        cpu = cpu_percent()
        now = int(time.time())
        if now <= 0:
            raise ValueError
        sample = {
            "version": 1,
            "sampled_at_unix_s": now,
            "available_ram_bytes": available_ram(),
            "cpu_percent": cpu,
            "logical_cpus": cpus,
            "heavy_busy": heavy_busy(),
        }
    except (OSError, ValueError, OverflowError):
        print("Capacity unavailable.", file=sys.stderr)
        return 1
    print(json.dumps(sample, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
