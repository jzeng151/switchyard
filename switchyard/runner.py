"""Public recipe and status protocol; no shell or arbitrary argv accepted."""

import hashlib
import json
from dataclasses import dataclass
import os
import sys
import uuid
from pathlib import Path


RECIPES = ("unittest", "npm-test", "npm-build", "vitest", "playwright")
GRANT_LIFETIME_SECONDS = 60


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


def local_file(path, problem):
    if (
        not path.is_absolute()
        or path.drive.startswith("\\\\")
        or not path.is_file()
        or path.resolve(strict=True) != path
    ):
        raise ValueError(problem)
    return path


def npm_recipe(root, node, name, manifest):
    if (root / ".npmrc").exists():
        raise ValueError("Use an npm project without a local .npmrc")
    scripts = manifest.get("scripts")
    action = name.removeprefix("npm-")
    if not isinstance(scripts, dict) or action not in scripts:
        raise ValueError(
            f"Define scripts.{action} in package.json or select a different recipe."
        )
    selected = {
        key: scripts[key]
        for key in ("pre" + action, action, "post" + action)
        if key in scripts
    }
    for key, command in selected.items():
        if not isinstance(command, str) or not command.strip():
            raise ValueError(
                f"Set scripts.{key} in package.json to a nonempty command."
            )
    preview = json.dumps(selected, ensure_ascii=True)
    if len(preview) > 1500:
        raise ValueError(
            "Shorten the npm scripts in package.json so the approval preview fits 1,500 characters."
        )
    cli = local_file(
        node.parent / "node_modules/npm/bin/npm-cli.js",
        "Cannot find a direct npm-cli.js beside Node. Set node_executable to a Node installation with bundled npm.",
    )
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


def invalid_constant(_value):
    # Python's decoder otherwise accepts NaN and Infinity in package.json.
    raise ValueError("Invalid JSON number")


def read_package(root):
    package = local_file(
        root / "package.json",
        "Use a project with a readable, non-redirected package.json at its root.",
    )
    try:
        with package.open("rb") as stream:
            raw = stream.read(2_000_001)
    except OSError as exc:
        raise ValueError(
            "Cannot read package.json. Check permissions and file locks."
        ) from exc
    if len(raw) > 2_000_000:
        raise ValueError("Reduce package.json to at most 2,000,000 bytes.")
    try:
        manifest = json.loads(raw.decode("utf-8-sig"), parse_constant=invalid_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError(
            "Fix package.json: use valid UTF-8 JSON without excessive nesting."
        ) from exc
    if not isinstance(manifest, dict):
        raise ValueError("Use a JSON object at the top level of package.json.")
    return raw, manifest


def resolve(root, name="unittest", executable=""):
    if name == "unittest":
        return Recipe(name, tuple(recipe()))
    if name not in RECIPES:
        raise ValueError("Unknown Switchyard recipe")
    if not isinstance(executable, (str, Path)) or not str(executable).strip():
        raise ValueError(
            "Set node_executable to the absolute path of a trusted local node.exe."
        )
    node = Path(executable)
    node_error = "Set node_executable to an existing absolute local node.exe file without redirects."
    if node.name.lower() != "node.exe":
        raise ValueError(node_error)
    local_file(node, node_error)
    raw, manifest = read_package(root)
    if name.startswith("npm-"):
        cli, flags, preview = npm_recipe(root, node, name, manifest)
    else:
        if name == "playwright":
            entry, flags = (
                "node_modules/@playwright/test/cli.js",
                ("test", "--workers=1"),
            )
        else:
            entry, flags = "node_modules/vitest/vitest.mjs", ("run", "--maxWorkers=2")
        cli = local_file(
            root / entry,
            f"Missing or redirected {entry}. Check the project's installed dependencies and use a direct local file.",
        )
        preview = ""
    st = node.stat()
    digest = hashlib.sha256(raw)
    try:
        with cli.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    except OSError as exc:
        raise ValueError(
            f"Cannot read {cli.name}. Check permissions and file locks."
        ) from exc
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
    # Never take the startup byte, even briefly: the supervisor creates the
    # owner file before making its single nonblocking claim. The native reader
    # checks the final handle name, so expand short directory names first.
    import _winapi

    from . import queue_windows

    return queue_windows.lease_held(Path(_winapi.GetLongPathName(str(job))) / "owner")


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
    return (
        type(issued) in (float, int) and now - GRANT_LIFETIME_SECONDS <= issued <= now
    )


def status(job):
    if (job / "result.json").is_file():
        return json.loads((job / "result.json").read_text(encoding="utf8"))
    state = "cleanup_unverified"
    try:
        held = lease_held(job)
    except FileNotFoundError:
        # The job directory predates the human decision. Only a fresh grant
        # buys startup time, and never after an owner has lost its lease.
        try:
            if grant_is_current(read_metadata(job / "grant.json")):
                state = "starting"
        except (OSError, ValueError, RecursionError):
            pass
    except (OSError, ValueError):
        pass  # An unreadable or invalid owner cannot establish a live lease.
    else:
        if held:
            state = "stopping" if (job / "cancel").exists() else "running"
        elif (job / "result.json").is_file():
            return json.loads((job / "result.json").read_text(encoding="utf8"))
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
            if p == root:
                raise ValueError("Configure an existing, direct project directory.")
            raise ValueError(
                "Provide a direct tests/ directory at the project root for unittest discovery."
            )
        st = p.stat()
        result.append([st.st_dev, st.st_ino])
    return result
