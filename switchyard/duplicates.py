"""Best-effort hints only. A matching sample never changes authorization or launch."""

import hashlib
import json
import os
import re
import stat
import time
from itertools import islice
from typing import NamedTuple
from pathlib import Path

if __package__:
    from . import inputs, runner
else:  # Direct, isolated supervisor invocation.
    import inputs
    import runner


_UNAVAILABLE = (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError)


def _marker(job, session, grant, sample):
    # Bind the sample to this particular launch. A copied or edited grant,
    # owner or fingerprint isn't evidence of what the supervisor started.
    data = json.dumps([job.name, session, grant, sample], allow_nan=False)
    return {
        "start_fingerprint": sample,
        "binding": hashlib.sha256(data.encode()).hexdigest(),
    }


def evidence(job, grant, sample):
    if sample:
        try:
            session = runner.read_metadata(job / "session.json")["session"]
            return _marker(job, session, grant, sample)
        except _UNAVAILABLE:
            pass  # Missing evidence never changes the launch decision.
    return None


def _running(job, session_id=None):
    try:
        if (
            not re.fullmatch("[a-f0-9]{32}", job.name)
            or job.is_symlink()
            or job.is_junction()
            or not (job / "match.json").is_file()
        ):
            return None
        session = runner.read_metadata(job / "session.json")["session"]
        if (
            not isinstance(session, str)
            or not session
            or (session_id is not None and session != session_id)
        ):
            return None
        grant = runner.read_metadata(job / "grant.json")
        marker = runner.read_metadata(job / "match.json")
        sample = marker["start_fingerprint"]
        if (
            not re.fullmatch("[a-f0-9]{64}", sample)
            or marker != _marker(job, session, grant, sample)
            or not runner.lease_held(job)
            or (job / "result.json").exists()
            or (job / "cancel").exists()
        ):
            return None
        # The first five arguments identify the supervisor and this unique job.
        settings = json.dumps(
            [grant["command"][5:], grant["evidence"], grant["identity"]]
        )
        return session, settings, sample
    except _UNAVAILABLE:
        return None


class Hints(NamedTuple):
    matches: list[str]
    recent: list[str]


class Advisory(NamedTuple):
    hints: Hints
    other_chats: int
    limited: bool


class _Seen(NamedTuple):
    session: str
    sample: str | None
    binding: str | None
    identity: tuple


_MAX_ENTRIES = 1024


def check_recipe_reads(root, name, executable, policy, *, allow_hardlinks=False):
    """Carry prerequisite sharing restrictions into the same source scan."""
    from . import queue_windows as windows

    scan = inputs.AdvisoryScan(policy.check_read, allow_hardlinks=allow_hardlinks)
    windows.directory(root)
    if name == "unittest":
        windows.directory(root / "tests")
        return scan
    node = Path(executable)
    if name.startswith("npm-"):
        cli = node.parent / "node_modules/npm/bin/npm-cli.js"
    elif name == "playwright":
        cli = root / "node_modules/@playwright/test/cli.js"
    else:
        cli = root / "node_modules/vitest/vitest.mjs"
    for path in (node, root / "package.json", cli):
        windows.directory(path.parent)
        scan.check_source(path.lstat())
        if scan.check_read(path):
            raise PermissionError
    return scan


class _Jobs:
    """Read only direct, policy-approved metadata in this profile. Never open logs."""

    def __init__(self, folder, policy):
        from . import queue_windows as windows

        self.windows = windows
        self.policy = policy
        self.source = folder
        self.folder, self.identity = windows.expanded_directory(folder)
        self.verify()

    def check(self, path):
        original = self.source / path.relative_to(self.folder)
        if self.policy.check_read(path) or (
            original != path and self.policy.check_read(original)
        ):
            raise PermissionError

    def verify(self):
        self.check(self.folder)
        for base in {self.source, self.folder}:
            if (
                self.policy.check_read(base.parent)
                or self.windows.directory(base) != self.identity
            ):
                raise PermissionError

    def _regular_exists(self, path):
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        if not self.windows.regular(info):
            raise ValueError
        return True

    def inactive(self, job):
        # Only rule out entries under the verified jobs root. No file contents
        # or positive evidence here: inspect repeats all checks for candidates.
        info = job.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
        if self.settled(job, self._regular_exists):
            return True
        # Validate even a lone stop marker, but never take it as a result.
        self._regular_exists(job / "cancel")
        # A missing grant alone could be damaged launch evidence.
        return not any(
            self._regular_exists(job / name)
            for name in ("grant.json", "owner", "match.json", "live.json")
        )

    def present(self, path):
        exists = self._regular_exists(path)
        self.check(path)
        return exists

    @staticmethod
    def settled(job, exists):
        # Result files contain private output. Only inspect marker metadata.
        return exists(job / "result.json") and not (
            exists(job / "cancel") and exists(job / "cleanup_unverified")
        )

    def read(self, path):
        self.check(path)
        raw = self.windows.read(path)
        record = json.loads(raw.decode("utf8"))
        # The supervisor publishes canonical JSON. Don't accept ambiguous keys.
        canonical = json.dumps(record, allow_nan=False).encode()
        if not isinstance(record, dict) or canonical != raw:
            raise ValueError
        return record

    def stamps(self, job):
        # The supervisor never replaces these files during execution. Even a
        # byte-identical replacement cannot confirm a previously seen lease.
        files = [
            (job / name).lstat()
            for name in ("grant.json", "session.json", "match.json", "owner")
        ]
        if files[-1].st_size or not all(self.windows.regular(info) for info in files):
            raise ValueError
        return tuple((s.st_dev, s.st_ino, s.st_mtime_ns) for s in files)

    def verify_unclaimed(self, job, directory_id, owner, grant, *, stopping):
        # The supervisor creates owner before launch and never removes it.
        # Expiry alone says nothing about a job that already started.
        if self.present(job / "owner") or self.present(job / "live.json"):
            raise ValueError
        if (
            self.read(job / "session.json") != owner
            or self.read(job / "grant.json") != grant
            or self.windows.directory(job) != directory_id
        ):
            raise ValueError
        # Stop can also target an approval that never launched.
        expected = {"grant.json", "session.json"}
        if stopping:
            expected.add("cancel")
        with os.scandir(job) as entries:
            names = {entry.name for entry in islice(entries, len(expected) + 1)}
        if names != expected:
            raise ValueError

    def inspect(self, job, selected, *, recent_for=None, owner_only=None):
        directory_id = self.windows.directory(job)
        self.check(job)
        if self.settled(job, self.present):
            return None
        if not self.present(job / "grant.json"):
            if any(
                self.present(job / name)
                for name in ("owner", "match.json", "live.json")
            ):
                raise ValueError
            return None  # Submitted but never approved.
        owner = self.read(job / "session.json")
        session = owner["session"]
        if owner_only is not None and owner_only != session:
            return None
        root, seconds, plan, identity = selected
        grant = self.read(job / "grant.json")
        expected = runner.command(self.source / job.name, root, seconds, plan)
        if (
            grant["command"] != expected
            or grant["evidence"] != plan.evidence
            or json.dumps(grant["identity"]) != json.dumps(identity)
        ):
            return None
        # The grant can legitimately be older than the startup grace period.
        approved = grant["approval_fingerprint"]
        now = time.time()
        if (
            type(grant["issued"]) not in (float, int)
            or not 0 < grant["issued"] <= now
            or (approved is not None and not re.fullmatch("[0-9a-f]{64}", approved))
        ):
            raise ValueError
        if (
            not isinstance(session, str)
            or not session.strip()
            or (owner.get("key") is not None and not isinstance(owner["key"], str))
            or owner.get("recipe", plan.name) != plan.name
            or (
                owner.get("project") is not None
                and not re.fullmatch("[a-z][a-z0-9_-]{0,47}", owner["project"])
            )
        ):
            raise ValueError
        stopping = self.present(job / "cancel")
        sampled = self.present(job / "match.json")
        if not sampled and grant["issued"] < now - runner.GRANT_LIFETIME_SECONDS:
            self.verify_unclaimed(job, directory_id, owner, grant, stopping=stopping)
            return None
        # A stop request suppresses matches and recent hints, not uncertainty.
        if stopping:
            raise ValueError
        if not sampled:
            # A fresh approval is a separate, unsampled hint for its owner only.
            if (
                session == recent_for
                and runner.grant_is_current(grant)
                and not self.present(job / "live.json")
                and (
                    not self.present(job / "owner")
                    or self.windows.lease_held(job / "owner")
                )
            ):
                return _Seen(session, None, None, directory_id)
            raise ValueError
        marker = self.read(job / "match.json")
        sample = marker["start_fingerprint"]
        if (
            not re.fullmatch("[a-f0-9]{64}", sample)
            or marker != _marker(job, session, grant, sample)
            or not self.present(job / "owner")
            or not self.windows.lease_held(job / "owner")
            or self.windows.directory(job) != directory_id
        ):
            raise ValueError
        if self.settled(job, self.present):
            return None
        if self.present(job / "cancel"):
            raise ValueError
        observed = directory_id, self.stamps(job)
        return _Seen(session, sample, marker["binding"], observed)


def survey(folder, session, selected, policy, *, for_run=False, include_others=True):
    """Sample the selected worktree once and recheck each observed launch."""
    unknown = Advisory(Hints([], []), 0, True)
    try:
        try:
            jobs = _Jobs(folder, policy)
        except FileNotFoundError:
            return Advisory(Hints([], []), 0, False)
        candidates, recent = {}, []
        limited = False
        with os.scandir(jobs.folder) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    limited = True
                    if not for_run:
                        break
                if not re.fullmatch("[a-f0-9]{32}", entry.name):
                    continue
                job = jobs.folder / entry.name
                try:
                    if jobs.inactive(job):
                        continue
                    # Preserve own hints even without a shareable selection or
                    # beyond the shared budget. Stop at the owner for other chats.
                    shared = include_others and index < _MAX_ENTRIES
                    launch = jobs.inspect(
                        job,
                        selected,
                        recent_for=session if for_run else None,
                        owner_only=None if shared else session,
                    )
                    if launch and launch.sample is None:
                        recent.append(job.name)
                    elif launch:
                        candidates[job] = launch
                except _UNAVAILABLE:
                    limited = True
        matches, other = [], 0
        if candidates:
            root, _, plan, _ = selected
            scan = check_recipe_reads(
                root,
                plan.name,
                plan.argv[0],
                policy,
                allow_hardlinks=for_run
                and any(item.session == session for item in candidates.values()),
            )
            sample = inputs.fingerprint(root, plan.name, advisory=scan)
            if not sample or not scan.shareable:
                limited = True
            for job, launch in candidates.items():
                try:
                    if not scan.shareable and launch.session != session:
                        continue
                    if launch.sample != sample:
                        continue
                    current = jobs.inspect(job, selected, owner_only=launch.session)
                    if current is None:
                        continue
                    if current != launch:
                        limited = True
                    elif launch.session == session:
                        matches.append(job.name)
                    else:
                        other += 1
                except _UNAVAILABLE:
                    limited = True
        jobs.verify()
        return Advisory(Hints(sorted(matches), sorted(recent)), other, limited)
    except Exception:
        # Policy and filesystem failures never disclose details or block launch.
        return unknown


def _recent(job, session, root, seconds, plan, identity):
    # A receipt can arrive before the supervisor has sampled anything.
    # Report only an approval, not a claim about files or a live worker.
    try:
        if (
            not re.fullmatch("[a-f0-9]{32}", job.name)
            or job.is_symlink()
            or job.is_junction()
            or any(
                (job / name).exists()
                for name in ("result.json", "cancel", "live.json", "match.json")
            )
        ):
            return False
        if runner.read_metadata(job / "session.json")["session"] != session:
            return False
        grant = runner.read_metadata(job / "grant.json")
        return (
            runner.grant_is_current(grant)
            and grant["command"] == runner.command(job, root, seconds, plan)
            and grant["identity"] == identity
            and grant["evidence"] == plan.evidence
            and (not (job / "owner").exists() or runner.lease_held(job))
        )
    except _UNAVAILABLE:
        return False


def find(
    jobs_dir: Path,
    session_id: str,
    root: Path,
    seconds: int,
    plan: runner.Recipe,
    identity: list,
) -> Hints:
    """Scan the approved scope once, only for an otherwise comparable live run."""
    if not session_id:
        return Hints([], [])
    settings = json.dumps(
        [runner.workload(root, seconds, plan), plan.evidence, identity]
    )
    candidates, recent = [], []
    try:
        for job in jobs_dir.iterdir():
            if _recent(job, session_id, root, seconds, plan, identity):
                recent.append(job.name)
            elif (key := _running(job, session_id)) and key[1] == settings:
                candidates.append(job)
    except OSError:
        return Hints([], [])
    sample = inputs.fingerprint(root, plan.name) if candidates else None
    # A job can finish or be cancelled during the source scan.
    target = session_id, settings, sample
    matches = sorted(
        job.name for job in candidates if sample and _running(job, session_id) == target
    )
    return Hints(matches, sorted(recent))


def groups(jobs: list[Path]) -> dict[str, list[str]]:
    """Compare only stored launch samples, never rescan projects for the panel."""
    buckets = {}
    for job in sorted(set(jobs)):
        if key := _running(job):
            buckets.setdefault(key, []).append(job.name)
    return {
        job_id: [other for other in ids if other != job_id]
        for ids in buckets.values()
        if len(ids) > 1
        for job_id in ids
    }
