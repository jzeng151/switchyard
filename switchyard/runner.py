"""Public recipe and status protocol; no shell or arbitrary argv accepted."""

import hashlib
import json
from dataclasses import dataclass
import os
import sys
import uuid
from pathlib import Path


RECIPES = ("unittest", "npm-test", "npm-build", "vitest", "playwright")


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


@dataclass(frozen=True)
class Recipe:
    name: str
    argv: tuple[str, ...]
    evidence: str = ""
    preview: str = ""


def local_file(path):
    if (
        not path.is_absolute()
        or path.drive.startswith("\\\\")
        or not path.is_file()
        or path.resolve(strict=True) != path
    ):
        raise ValueError(f"Missing or redirected local file: {path}")
    return path


def npm_recipe(root, node, name, manifest):
    if (root / ".npmrc").exists():
        raise ValueError("Use an npm project without a local .npmrc")
    data = json.loads(manifest.decode("utf-8-sig"))
    scripts = data.get("scripts") if isinstance(data, dict) else None
    action = name.removeprefix("npm-")
    if not isinstance(scripts, dict) or not scripts.get(action):
        raise ValueError(f"Missing npm {action} script")
    selected = {
        key: scripts[key]
        for key in ("pre" + action, action, "post" + action)
        if key in scripts
    }
    if not all(isinstance(cmd, str) and cmd.strip() for cmd in selected.values()):
        raise ValueError("Invalid npm script")
    preview = json.dumps(selected, ensure_ascii=True)
    if len(preview) > 1500:
        raise ValueError("Script list too long for approval")
    cli = local_file(node.parent / "node_modules/npm/bin/npm-cli.js")
    return (
        cli,
        (
            "--prefix",
            str(root),
            "--workspaces=false",
            "--ignore-scripts=false",
            "--offline",
            "run",
            action,
        ),
        preview,
    )


def resolve(root, name="unittest", executable=""):
    if name == "unittest":
        return Recipe(name, tuple(recipe()))
    if name not in RECIPES:
        raise ValueError("Unknown Switchyard recipe")
    node = local_file(Path(executable))
    if node.name.lower() != "node.exe":
        raise ValueError("Configure an absolute node.exe path")
    package = local_file(root / "package.json")
    if package.stat().st_size > 2_000_000:
        raise ValueError("Oversized package.json")
    raw = package.read_bytes()
    if name == "playwright":
        cli = local_file(root / "node_modules/@playwright/test/cli.js")
        flags, preview = ("test", "--workers=1"), ""
    elif name == "vitest":
        cli = local_file(root / "node_modules/vitest/vitest.mjs")
        flags, preview = ("run", "--maxWorkers=2"), ""
    else:
        cli, flags, preview = npm_recipe(root, node, name, raw)
    st = node.stat()
    digest = hashlib.sha256(raw)
    digest.update(hashlib.sha256(cli.read_bytes()).digest())
    digest.update(str((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)).encode())
    return Recipe(name, (str(node), str(cli), *flags), digest.hexdigest(), preview)


def command(job, root, timeout, plan=None):
    plan = plan or resolve(root)
    return [
        sys.executable,
        "-I",
        "-B",
        str(Path(__file__).with_name("supervise.py").resolve()),
        str(job),
        *workload(root, timeout, plan),
    ]


def workload(root, timeout, plan):
    return [str(root), str(timeout), plan.name, "--", *plan.argv]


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
                # Live snapshots can wait for the next tick, not block Stop.
                if not durable or attempt == 7:
                    raise
                time.sleep(0.01)
    finally:
        tmp.unlink(missing_ok=True)


def lease_held(job):
    import msvcrt

    with (job / "owner").open("r+b") as f:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        except PermissionError:
            return True
        return False


def read_metadata(path):
    with path.open("rb") as f:
        data = f.read(65537)
    if len(data) > 65536:
        raise ValueError("Oversized job metadata")
    return json.loads(data.decode("utf8"))


def grant_is_current(grant):
    import time

    issued = grant.get("issued") if isinstance(grant, dict) else None
    now = time.time()
    return type(issued) in (float, int) and now - 60 <= issued <= now


def status(job):
    if (job / "result.json").is_file():
        return json.loads((job / "result.json").read_text(encoding="utf8"))
    state = "cleanup_unverified"
    try:
        if lease_held(job):
            state = "stopping" if (job / "cancel").exists() else "running"
        elif (job / "result.json").is_file():
            return json.loads((job / "result.json").read_text(encoding="utf8"))
    except FileNotFoundError:
        # The job directory predates the human decision. Only a fresh grant
        # buys startup time, and never after an owner has lost its lease.
        try:
            if grant_is_current(read_metadata(job / "grant.json")):
                state = "starting"
        except (OSError, ValueError, RecursionError):
            pass
    try:
        live = json.loads((job / "live.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        live = {}
    return {**live, "state": state, "tree_empty": None, "exit_code": None}


def approval_sample(root, name):
    import time

    if __package__:
        from .inputs import fingerprint
    else:
        from inputs import fingerprint

    # Sampling must not extend the existing approval lifetime.
    return time.time(), fingerprint(root, name)


def authorize(job, root, timeout, plan=None, identity=None, *, sample=None):
    plan = plan or resolve(root)
    identity = identity or worktree_identity(root, plan.name)
    issued, approved = (
        sample if sample is not None else approval_sample(root, plan.name)
    )
    publish(
        job / "grant.json",
        {
            "command": command(job, root, timeout, plan),
            "evidence": plan.evidence,
            "issued": issued,
            "approval_fingerprint": approved,
            "identity": identity,
        },
    )


def worktree_identity(root, name="unittest"):
    # Notice a replaced folder or junction even if the textual path is unchanged.
    result = []
    for p in (root, root / "tests") if name == "unittest" else (root,):
        if not p.is_absolute() or not p.is_dir() or p.resolve(strict=True) != p:
            raise ValueError(
                "Trusted project or tests directory is missing or redirected"
            )
        st = p.stat()
        result.append([st.st_dev, st.st_ino])
    return result
