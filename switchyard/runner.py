"""Public recipe and status protocol; no shell or arbitrary argv accepted."""

import json
import os
import sys
import uuid
from pathlib import Path


def recipe():
    return [
        sys.executable,
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "unittest",
        "discover",
        "-s",
        "tests",
    ]


def command(job, root, timeout):
    return [
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).with_name("supervise.py").resolve()),
        str(job),
        str(root),
        str(timeout),
        "--",
        *recipe(),
    ]


def publish(path, data, *, durable=True):
    import time

    tmp = path.with_name(uuid.uuid4().hex + ".tmp")
    with tmp.open("x", encoding="utf8") as f:
        json.dump(data, f)
        f.flush()
        if durable:
            os.fsync(f.fileno())
    # Readers can briefly deny replacement on Windows. Retry sharing conflicts.
    try:
        for attempt in range(8):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.01)
    finally:
        tmp.unlink(missing_ok=True)


def status(job):
    import msvcrt
    import time

    if (job / "result.json").is_file():
        return json.loads((job / "result.json").read_text(encoding="utf8"))
    state = "cleanup_unverified"
    try:
        with (job / "owner").open("r+b") as f:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except PermissionError:
                state = "stopping" if (job / "cancel").exists() else "running"
            else:
                if (job / "result.json").is_file():
                    return json.loads((job / "result.json").read_text(encoding="utf8"))
    except FileNotFoundError:
        if time.time() - job.stat().st_ctime < 60:
            state = "starting"
    try:
        live = json.loads((job / "live.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        live = {}
    return {**live, "state": state, "tree_empty": None, "exit_code": None}


def authorize(job, root, timeout):
    import time

    publish(
        job / "grant.json",
        {
            "command": command(job, root, timeout),
            "issued": time.time(),
            "identity": worktree_identity(root),
        },
    )


def worktree_identity(root):
    # Notice a replaced folder or junction even if the textual path is unchanged.
    result = []
    for p in (root, root / "tests"):
        if not p.is_absolute() or not p.is_dir() or p.resolve(strict=True) != p:
            raise ValueError(
                "Trusted project or tests directory is missing or redirected"
            )
        st = p.stat()
        result.append([st.st_dev, st.st_ino])
    return result
