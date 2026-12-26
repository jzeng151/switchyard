"""Session-authorized views shared by Desktop and the agent tools."""

import json
import re

from . import duplicates, runner

ACTIVE = {"starting", "running", "stopping"}
RECENT = 20


def owner(job, session):
    if not session or not re.fullmatch("[a-f0-9]{32}", job.name):
        return None
    try:
        if job.is_symlink() or job.is_junction():
            return None
        record = json.loads((job / "session.json").read_text(encoding="utf8"))
        if isinstance(record, dict) and record.get("session") == session:
            return record
    except (OSError, ValueError):
        pass
    return None


def owned(call, job_id):
    if not isinstance(job_id, str) or not re.fullmatch("[a-f0-9]{32}", job_id):
        return None, None
    job = call.services.data_dir / "jobs" / job_id
    metadata = owner(job, call.session_id)
    return (job, metadata) if metadata else (None, None)


def labeled_status(job, metadata):
    record = runner.status(job)
    record.setdefault("recipe", metadata.get("recipe", "check"))
    record["project"] = metadata.get("project")
    return record


def summary(job, metadata, issued):
    record = labeled_status(job, metadata)
    return {
        "job_id": job.name,
        "project": record["project"],
        "recipe": record["recipe"],
        "submitted_at_unix_s": issued,
        "possible_duplicates": [],
        **{
            key: record[key]
            for key in (
                "state",
                "exit_code",
                "tree_empty",
                "metrics",
                "inputs_before_launch",
                "inputs",
                "leftovers_ended",
                "output_complete",
            )
            if key in record
        },
    }


def page(folder, session):
    if not session:
        return {"error": "Select a chat first"}
    # Filter before reading results: they contain both streams. Avoid opening
    # every old result (up to two 64 KiB tails per job) on each refresh.
    items = []
    limited = False
    for job in folder.glob("*"):
        meta = owner(job, session)
        if not meta or not (job / "grant.json").is_file():
            continue
        try:
            issued = job.stat().st_ctime
            try:
                when = (job / "result.json").stat().st_mtime
            except FileNotFoundError:
                when = issued
            items.append((when, issued, job, meta))
        except OSError:
            limited = True
    active = []
    recent = []
    for _, issued, job, meta in sorted(items, reverse=True):
        if len(recent) >= RECENT and (job / "result.json").is_file():
            limited = True
            continue
        try:
            row = summary(job, meta, issued)
            if not all(
                isinstance(row.get(k), str) and row[k] for k in ("state", "recipe")
            ):
                limited = True
                continue
            if row["state"] in ACTIVE:
                active.append(row)
            elif len(recent) < RECENT:
                recent.append(row)
            else:
                limited = True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            limited = True
    peers = duplicates.groups(
        [folder / row["job_id"] for row in active if row["state"] == "running"]
    )
    for row in active:
        row["possible_duplicates"] = peers.get(row["job_id"], [])
    return {"jobs": active + recent, "limited": limited}
