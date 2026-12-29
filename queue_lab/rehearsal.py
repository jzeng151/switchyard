"""Rehearse switching new generated checks to the pilot and back. No live mode."""

import json
import os
import stat
from pathlib import Path
from tempfile import TemporaryDirectory

from .benchmark import _Parser, _direct, _queued
from .coordinator import scratch_root
from .recipes import RecipeHost


def _require(condition):
    if not condition:
        raise RuntimeError("Rehearsal evidence incomplete")


def _scratch():
    # Mirror Hermes' workdir alphabet and reserve space for the generated
    # project within the Windows process current-directory limit.
    root = Path(os.environ.get("QUEUE_LAB_SCRATCH", ""))
    _require(len(str(root).encode("utf-16-le")) <= 239 * 2)
    _require(all(c.isalnum() or c in r"/\:_-.~ +@=," for c in root.as_posix()))
    _require(root.is_absolute() and len(root.drive) == 2 and ".." not in root.parts)
    # Check existing parents before scratch_root creates any missing children.
    for part in (*reversed(root.parents), root):
        try:
            info = part.lstat()
        except FileNotFoundError:
            break
        _require(not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    _require(root.resolve() == root)
    base = scratch_root()
    _require(base == root and str(base.resolve(strict=True)) == str(base))
    return base


def _grants(root, slots):
    # Unlike rglob, scandir propagates enumeration errors. Missing worker
    # homes, redirected entries and unverifiable files are not negative proof.
    homes = {root / str(n) / "HERMES_HOME" for n in range(slots)}
    pending = [root]
    grants = set()
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            homes.discard(folder)
            for entry in entries:
                path = Path(entry.path)
                info = path.lstat()
                _require(
                    not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                )
                if entry.name.casefold() == "grant.json":
                    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                    grants.add((path, info.st_ino, info.st_size, info.st_mtime_ns))
                elif stat.S_ISDIR(info.st_mode):
                    pending.append(path)
    _require(not homes)
    return grants


def _pilot(host):
    owner = host.client()
    _require(not owner.tickets())
    check = _queued(owner, host.projects / "api")
    _require(check.ok and check.tree_empty)
    grants = _grants(host.projects, 1)
    _require(len(grants) == 1)

    # Leave one prompt unanswered and another request behind it. Neither
    # ticket nor the earlier grant can become work on the restored route.
    pending = owner.submit("api", "unittest")
    owner.approval(pending)
    queued = owner.submit("api", "unittest")
    _require(owner.status(queued)["state"] == "queued")
    host.stop()
    for ticket in (pending, queued):
        result = owner.wait(ticket, seconds=15)
        _require(result["state"] == "cancelled")
        _require((result["started"] is None) == (ticket == queued))
    _require(_grants(host.projects, 2) == grants)


def _settings(mode):
    return json.dumps({"route": mode}, sort_keys=True).encode() + b"\n"


def _probe(route, expected):
    # Read the settings used by this trial only. No path, project or command
    # is selected from disk. Each phase must finish before the next starts.
    data = route.read_bytes()
    _require(data == _settings(expected))
    mode = json.loads(data)["route"]
    with RecipeHost(adaptive=mode == "adaptive") as host:
        if mode == "direct":
            check = _direct(host.projects / "api")
            _require(check.ok and check.tree_empty)
        else:
            _pilot(host)
    _require(not host.projects.exists() and route.read_bytes() == data)


def _exercise(folder, report):
    route = folder / "route.json"
    backup = folder / "previous.json"
    staged = folder / "staged.json"
    target = report["target"]
    report["phase"] = "baseline"
    route.write_bytes(_settings("direct"))
    _probe(route, "direct")
    report["baseline"] = True

    report["phase"] = "stage"
    original = route.read_bytes()
    _require(original == _settings("direct"))
    backup.write_bytes(original)
    staged.write_bytes(_settings(target))
    _require(
        backup.read_bytes() == original and staged.read_bytes() == _settings(target)
    )
    _require(route.read_bytes() == original)
    try:
        staged.replace(route)
        report["phase"] = "pilot"
        _probe(route, target)
        report.update(pilot=True, pending_cancelled=True)
    finally:
        phase = report["phase"]
        report.update(phase="rollback", restored=False)
        _require(backup.read_bytes() == original)
        backup.replace(route)
        _require(route.read_bytes() == original)
        report.update(phase=phase, restored=True)

    # Failure restores the settings only. Never try to prove recovery by
    # launching more work after a failed or interrupted pilot.
    report["phase"] = "recheck"
    _probe(route, "direct")
    report.update(rechecked=True, phase="cleanup")


def main(argv=None):
    parser = _Parser(prog="rehearsal", description=__doc__, allow_abbrev=False)
    parser.add_argument("--disposable", action="store_true", required=True)
    parser.add_argument("--adaptive", action="store_true")
    args = parser.parse_args(argv)
    report = dict(
        target="adaptive" if args.adaptive else "fixed",
        phase="setup",
        baseline=False,
        pilot=False,
        pending_cancelled=False,
        restored=None,
        rechecked=False,
    )
    try:
        with TemporaryDirectory(prefix="rehearsal-", dir=_scratch()) as folder:
            _exercise(Path(folder), report)
    except (Exception, KeyboardInterrupt):
        if report["phase"] == "setup":
            report["hint"] = (
                "Set QUEUE_LAB_SCRATCH to a short, writable, direct local directory. "
                "Use an absolute path with letters, numbers, spaces, hyphens or underscores."
            )
        print(json.dumps(report))
        return 1
    report["phase"] = "verified"
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
