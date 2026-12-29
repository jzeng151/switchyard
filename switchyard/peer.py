"""A single operator-supplied capacity sample, never a remote control channel."""

import json
import os
import time
from pathlib import Path

from . import queue_windows as windows

FILENAME = "cachymain.json"
MAX_AGE_SECONDS = 60
MAX_BYTES = 1024
_FIELDS = {
    "version",
    "sampled_at_unix_s",
    "logical_cpus",
    "available_ram_bytes",
    "cpu_percent",
    "heavy_busy",
}


def _unique(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError
    return value


def decode(raw, now):
    """Accept only the numeric/boolean v1 wire format; never echo input."""
    if len(raw) > MAX_BYTES:
        raise ValueError
    data = json.loads(raw.decode("utf8"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or data.keys() != _FIELDS:
        raise ValueError
    for field, minimum, ceiling in (
        ("version", 1, 1),
        ("sampled_at_unix_s", 1, now),
        ("logical_cpus", 1, 65536),
        ("available_ram_bytes", 0, 2**63 - 1),
    ):
        if type(data[field]) is not int or not minimum <= data[field] <= ceiling:
            raise ValueError
    cpu = data["cpu_percent"]
    if cpu is not None and (
        type(cpu) not in (float, int) or not 0 <= cpu <= 100 or cpu != round(cpu, 1)
    ):
        raise ValueError
    if data["heavy_busy"] is not None and type(data["heavy_busy"]) is not bool:
        raise ValueError
    return data


def snapshot(services):
    """Missing, denied or unreliable data is unavailable, never idle."""
    try:
        source = Path(services.data_dir)
        root, identity = windows.expanded_directory(source)
        for base in (source, root) if str(root) != str(source) else (root,):
            if services.policy.check_read(base) or services.policy.check_read(
                base / FILENAME
            ):
                raise PermissionError
        path = root / FILENAME
        info = path.lstat()
        if not windows.regular(info) or not 0 < info.st_size <= MAX_BYTES:
            raise ValueError
        raw = windows.read(path)
        after = path.lstat()
        if (
            not os.path.samestat(info, after)
            or info.st_mtime_ns != after.st_mtime_ns
            or info.st_size != len(raw)
            or windows.directory(source) != identity
            or windows.directory(root) != identity
        ):
            raise ValueError
        now = int(time.time())
        data = decode(raw, now)
        age = now - data["sampled_at_unix_s"]
        if age > MAX_AGE_SECONDS:
            return {"status": "stale", "age_seconds": age}
        data.pop("version")
        return {"status": "fresh", "age_seconds": age, **data}
    except Exception:
        # Path, filesystem and SDK policy errors may contain private data.
        return {"status": "unavailable"}


def compare(services, local):
    # Keep the queue token, aliases and all ticket rows out of this summary.
    summary = {
        key: local[key]
        for key in (
            "sampled_at_unix_s",
            "health",
            "slot_ceiling",
            "busy",
            "free",
            "waiting",
            "cpu_percent",
            "gpu_percent",
            "available_ram_bytes",
            "available_commit_bytes",
        )
    }
    return {
        "windows": {**summary, "logical_cpus": os.cpu_count()},
        "cachymain": snapshot(services),
        "advisory": "Separate observations, not a reservation or permission to run. Windows queue counts exclude direct work.",
    }
