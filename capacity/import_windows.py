"""Operator utility, not a plugin tool. Accept one trusted sample via stdin."""

import json
import os
from pathlib import Path
import sys
import time
import uuid

from switchyard import peer, queue_windows as windows


def publish(raw):
    now = int(time.time())
    data = peer.decode(raw, now)
    if now - data["sampled_at_unix_s"] > peer.MAX_AGE_SECONDS:
        raise ValueError

    # No default profile, remote destination, arbitrary filename or shell.
    home = Path(os.environ["HERMES_HOME"])
    root, _ = windows.expanded_directory(home)
    for name in ("plugin-data", "switchyard"):
        root = root / name
        root.mkdir(exist_ok=True)
        windows.directory(root)
    # Serialize the timestamp check and replacement. Windows removes this
    # exclusive guard when the descriptor closes, even after a crash.
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_TEMPORARY
    lock = os.open(root / "cachymain.importing", flags)
    try:
        _replace(root, data)
    finally:
        os.close(lock)


def _replace(root, data):
    target = root / peer.FILENAME
    try:
        current = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not windows.regular(current):
            raise ValueError
        if current.st_size <= peer.MAX_BYTES:
            raw = windows.read(target)
            try:
                previous = peer.decode(raw, int(time.time()))
            except (ValueError, RecursionError):
                pass  # A valid import can repair malformed local data.
            else:
                if previous["sampled_at_unix_s"] > data["sampled_at_unix_s"]:
                    raise ValueError
    temporary = root / (uuid.uuid4().hex + ".tmp")
    # Exclusive creation keeps a failed import from truncating the last sample.
    stream = temporary.open("xb")
    try:
        with stream:
            stream.write(json.dumps(data, allow_nan=False).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        if len(sys.argv) != 1 or sys.stdin.isatty():
            raise ValueError
        publish(sys.stdin.buffer.read(peer.MAX_BYTES + 1))
    except (OSError, KeyError, ValueError, RecursionError, OverflowError):
        sys.exit("No snapshot imported. Check the profile, input and sample time.")
    print("Imported one CachyMain capacity sample.")
