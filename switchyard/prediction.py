"""Describe resource demand by source and kind; never infer a job identity."""

import time
from collections import Counter

if __package__:
    from .direct import WINDOW_DAYS
    from .estimates import MINIMUM, measured_range
else:
    from direct import WINDOW_DAYS
    from estimates import MINIMUM, measured_range


_FIELDS = ("elapsed_seconds", "cpu_seconds", "total_processes", "peak_commit_bytes")


def _valid_interval(row, now):
    elapsed = row["elapsed_seconds"]
    end = row["finished_at_unix_s"]
    return (
        elapsed >= 1e-9  # Do not divide by impossible sub-nanosecond durations.
        and row["started_at_unix_s"] < end <= now
        and abs(end - row["started_at_unix_s"] - elapsed) <= 0.25
    )


def predict(snapshot, source, kind):
    """Use only validated direct rows. Withhold a metric if even one success lacks it."""
    if snapshot["status"] != "ok":
        return {"status": snapshot["status"]}
    excluded = Counter()
    values = {field: [] for field in (*_FIELDS, "average_cores")}
    incomplete = snapshot["limited"]
    now = time.time()
    for row in snapshot["rows"]:
        if (row["source"], row["kind"]) != (source, kind):
            continue
        if row["state"] != "succeeded":
            excluded[row["state"]] += 1
            continue
        if not _valid_interval(row, now):
            incomplete = True
            excluded["invalid_interval"] += 1
            continue
        for field in _FIELDS:
            if row[field] is not None:
                values[field].append(row[field])
        # Divide inside the pair, not after summarizing independent counters.
        if row["cpu_seconds"] is not None:
            values["average_cores"].append(row["cpu_seconds"] / row["elapsed_seconds"])

    count = len(values["elapsed_seconds"])
    if incomplete:
        status = "incomplete"
    elif count < MINIMUM:
        status = "insufficient_history"
    elif any(len(v) != count for v in values.values()):
        status = "partial"
    else:
        status = "estimated"
    ready = status in ("estimated", "partial")
    return {
        "status": status,
        "source": source,
        "kind": kind,
        "window_days": WINDOW_DAYS,
        "samples": count,
        "minimum_samples": MINIMUM,
        "excluded": dict(excluded),
        "coverage": {k: len(v) for k, v in values.items()},
        "ranges": {
            k: measured_range(v) if ready and len(v) == count else None
            for k, v in values.items()
        },
        "advisory": (
            "Prior successes across this profile, not a guarantee or reservation. "
            "The same kind can mix different commands, projects and input sizes. "
            "Average CPU cores are not peak demand; peak commit is not RAM. "
            "Missing data and excluded outcomes can hide expensive runs."
        ),
    }
