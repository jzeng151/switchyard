"""Best-effort hints only. A matching sample never changes authorization or launch."""

import hashlib
import json
import re
import time
from typing import NamedTuple
from pathlib import Path

if __package__:
    from . import inputs, runner
else:  # Direct, isolated supervisor invocation.
    import inputs
    import runner


_UNAVAILABLE = (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError)


def _read(path):
    with path.open("rb") as f:
        data = f.read(65537)
    if len(data) > 65536:
        raise ValueError("Oversized job metadata")
    return json.loads(data.decode("utf8"))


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
            session = _read(job / "session.json")["session"]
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
        session = _read(job / "session.json")["session"]
        if (
            not isinstance(session, str)
            or not session
            or (session_id is not None and session != session_id)
        ):
            return None
        grant = _read(job / "grant.json")
        marker = _read(job / "match.json")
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
        if _read(job / "session.json")["session"] != session:
            return False
        grant = _read(job / "grant.json")
        return (
            0 <= time.time() - grant["issued"] <= 60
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
