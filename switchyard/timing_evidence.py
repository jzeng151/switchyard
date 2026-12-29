"""Read this session's direct runs. Never publish, persist or return log data."""

import json
import math
import os
import re
import time
from typing import NamedTuple

from . import duplicates, inputs, runner

_WINDOW_SECONDS = 30 * 86400
_MAX_ENTRIES = 1024
_MAX_READS = 1024
_MAX_BYTES = 8 * 1024 * 1024
_EXCLUDED = {"failed", "timed_out", "cancelled", "startup_failed", "approval_changed"}


class _Timing(NamedTuple):
    sample: str
    interval: tuple[float, float]
    pair: tuple[float, float]


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError
    return float(value)


def _timing(result, plan, approved, issued, now):
    if result["state"] in _EXCLUDED:
        return None
    if (
        result["state"] != "succeeded"
        or result["recipe"] != plan.name
        or type(result["exit_code"]) is not int
        or result["exit_code"] != 0
        or result["tree_empty"] is not True
        or result["leftovers_ended"] is not False
        or result["output_complete"] is not True
    ):
        raise ValueError
    start, end = result["start_fingerprint"], result["end_fingerprint"]
    if (
        not all(re.fullmatch("[a-f0-9]{64}", s) for s in (approved, start, end))
        or result["inputs_before_launch"] != inputs.compare(approved, start)
        or result["inputs"] != inputs.compare(start, end)
    ):
        raise ValueError
    if not approved == start == end:
        return None
    metrics = result["metrics"]
    launched = _number(metrics["started_at_unix_s"])
    finished = _number(metrics["finished_at_unix_s"])
    elapsed = _number(metrics["elapsed_seconds"])
    startup = launched - issued
    if (
        not 0 <= startup <= runner.GRANT_LIFETIME_SECONDS
        or not launched < finished <= now
        or abs(finished - launched - elapsed) > 0.25
    ):
        raise ValueError
    return _Timing(approved, (launched, finished), (startup, elapsed))


class _Limit(Exception):
    pass


class _Records(duplicates._Jobs):
    def __init__(self, folder, policy, stopped):
        super().__init__(folder, policy)
        self.stopped = stopped
        self.reads = _MAX_READS
        self.remaining = _MAX_BYTES

    def stamp(self, path):
        info = path.lstat()
        if not self.windows.regular(info):
            raise ValueError
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def charge(self, count):
        # Reserve the whole attempt, including the byte used to detect overflow
        # or observe a lock, before opening the file. Failures still count.
        if not self.reads or count > self.remaining:
            raise _Limit
        self.reads -= 1
        self.remaining -= count

    def record(self, path, size):
        limit = 2 * 1024 * 1024 if path.name == "result.json" else 16384
        if size > limit:
            raise ValueError
        self.charge(size + 1)
        raw = self.windows.read(path, max_bytes=size)
        record = json.loads(raw.decode("utf8"))
        if (
            not isinstance(record, dict)
            or json.dumps(record, allow_nan=False).encode() != raw
        ):
            raise ValueError
        return record


class _Job:
    """Pin each file before using its contents to authorize the next read."""

    def __init__(self, jobs, path):
        self.jobs = jobs
        self.path = path
        jobs.check(path)
        self.identity = jobs.windows.directory(path)
        self.files = {}

    def verify(self):
        if (
            self.jobs.stopped()
            or self.jobs.windows.directory(self.path) != self.identity
            or any(self.jobs.stamp(p) != stamp for p, stamp in self.files.items())
        ):
            raise ValueError

    def read(self, name):
        path = self.path / name
        self.jobs.check(path)
        if self.files:
            self.verify()
        stamp = self.files.setdefault(path, self.jobs.stamp(path))
        return self.jobs.record(path, stamp[-1])


def _matches(grant, job_path, selected):
    root, seconds, plan, expected = selected
    command, identity = grant["command"], grant["identity"]
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(arg, str) and arg for arg in command)
        or not isinstance(grant["evidence"], str)
        or not isinstance(identity, list)
        or len(identity) != len(expected)
        or not all(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) is int and n >= 0 for n in pair)
            for pair in identity
        )
    ):
        raise ValueError
    return (
        command == runner.command(job_path, root, seconds, plan)
        and grant["evidence"] == plan.evidence
        and identity == expected
    )


def _has_execution_evidence(job):
    # A denial or unclaimed grant cannot contribute a sample. Check names
    # under the validated job directory before spending any content reads.
    # Don't validate or open another chat's output. A positive observation
    # still needs all the ownership, policy and identity checks below.
    for name in (
        "result.json",
        "owner",
        "live.json",
        "match.json",
        "cleanup_unverified",
    ):
        try:
            (job.path / name).lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def _candidate(job, session, project, selected, now):
    jobs = job.jobs
    if not _has_execution_evidence(job):
        return None
    owner = job.read("session.json")
    if not isinstance(owner["session"], str) or not owner["session"].strip():
        raise ValueError
    if owner["session"] != session:
        return None
    # The first two single-project formats had no label. The earliest
    # didn't even name the recipe: never infer one or open its result.
    unlabelled = set(owner) == {"session", "key"}
    if unlabelled or set(owner) == {"session", "key", "recipe"}:
        owner_project = None
    else:
        owner_project = owner["project"]
    if (
        (owner.get("key") is not None and not isinstance(owner["key"], str))
        or (
            owner_project is not None
            and not re.fullmatch("[a-z][a-z0-9_-]{0,47}", owner_project)
        )
        or (not unlabelled and owner["recipe"] not in runner.RECIPES)
    ):
        raise ValueError
    plan = selected[2]
    if owner_project != project or (not unlabelled and owner["recipe"] != plan.name):
        return None
    # A missing grant beside execution evidence is damage, not a denial.
    grant = job.read("grant.json")
    issued = _number(grant["issued"])
    if issued > now:
        raise ValueError
    if issued < now - _WINDOW_SECONDS:
        return None
    if unlabelled:
        raise ValueError
    if not _matches(grant, jobs.source / job.path.name, selected):
        return None
    if not jobs.present(job.path / "result.json"):
        # A running check is not a completed sample. An abandoned claim or
        # orphaned output may instead mean we lost the completion record.
        owner_file = job.path / "owner"
        if jobs.present(owner_file):
            job.verify()
            jobs.charge(1)
            if jobs.windows.lease_held(owner_file):
                return None
        raise ValueError
    approved = grant["approval_fingerprint"]
    if approved is not None and not re.fullmatch("[a-f0-9]{64}", approved):
        raise ValueError
    if job.read("session.json") != owner:
        raise ValueError
    result = job.read("result.json")
    job.verify()
    return _timing(result, plan, approved, issued, now)


def _candidates(jobs, session, project, selected, now):
    candidates = []
    limited = False
    with os.scandir(jobs.folder) as entries:
        for index, entry in enumerate(entries):
            if index >= _MAX_ENTRIES:
                return candidates, True
            if jobs.stopped():
                return [], True
            if not re.fullmatch("[a-f0-9]{32}", entry.name):
                continue
            try:
                job = _Job(jobs, jobs.folder / entry.name)
                candidate = _candidate(job, session, project, selected, now)
                if candidate:
                    candidates.append((job, candidate))
            except _Limit:
                return candidates, True
            except duplicates._UNAVAILABLE:
                limited = True
    return candidates, limited


def collect(
    folder, session, project, selected, policy, *, stopped
) -> tuple[list[tuple[float, float]], bool]:
    """Return (approval-to-launch, execution) pairs and whether evidence is limited."""
    try:
        if stopped() or not isinstance(session, str) or not session.strip():
            return [], True
        now = _number(time.time())
        try:
            jobs = _Records(folder, policy, stopped)
        except FileNotFoundError:
            # Missing jobs is ordinary. A policy/expansion failure is not.
            try:
                folder.lstat()
            except FileNotFoundError:
                return [], False
            return [], True
        candidates, limited = _candidates(jobs, session, project, selected, now)
        jobs.verify()
        if stopped():
            return [], True
        if not candidates:
            return [], limited
        root, _, plan, identity = selected
        if policy.check_read(root):
            return [], True
        advisory = duplicates.check_recipe_reads(root, plan.name, plan.argv[0], policy)
        sample = inputs.fingerprint(root, plan.name, advisory=advisory)
        if (
            not sample
            or not advisory.shareable
            or stopped()
            or runner.worktree_identity(root, plan.name) != identity
        ):
            return [], True
        intervals = {}
        for job, candidate in candidates:
            if candidate.sample != sample:
                continue
            try:
                jobs.check(job.path)
                for path in job.files:
                    jobs.check(path)
                job.verify()
            except duplicates._UNAVAILABLE:
                limited = True
                continue
            if candidate.interval in intervals:
                # A copied result is not a second observation. Equal durations
                # from different wall-clock intervals are legitimate.
                limited = True
            else:
                intervals[candidate.interval] = candidate.pair
        jobs.verify()
        if stopped():
            return [], True
        return list(intervals.values()), limited
    except Exception:
        # A read or policy failure may include private paths or contents.
        return [], True
