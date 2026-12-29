"""Counterfactual admission on completed observation windows, never in the launch path."""

import time
from bisect import bisect_left, bisect_right

if __package__:
    from . import prediction
else:
    import prediction

MAX_SECONDS = 3600
HORIZON = 5
MAX_GAP = 1
DECISIONS = ("would_start", "would_wait", "fast_path", "unknown")
OUTCOMES = ("pressure", "clear", "unknown")
COUNTS = ("count", *OUTCOMES, "recovered", "wait_ms_sum")


def pressure(reading):
    cpu = reading.get("cpu_percent")
    ram = reading.get("available_ram_bytes")
    commit = reading.get("available_commit_bytes")
    if (
        type(cpu) not in (int, float)
        or not 0 <= cpu <= 100
        or any(type(n) is not int or n < 0 for n in (ram, commit))
    ):
        return "unknown"
    if cpu >= 80 or min(ram, commit) < 4 * 1024**3:
        return "pressure"
    return "clear"


def classify(forecast):
    if forecast["status"] != "estimated":
        return "unknown"
    ranges = forecast["ranges"]
    if (
        ranges["elapsed_seconds"]["median"] >= 10
        or ranges["average_cores"]["median"] >= 1
        or ranges["peak_commit_bytes"]["median"] >= 512 * 1024**2
    ):
        return "expensive"
    return "fast_path"


def _decision(cost, start, prior):
    if cost != "expensive":
        return cost
    if not prior or start - prior[1] > MAX_GAP:
        return "unknown"
    return {"pressure": "would_wait", "clear": "would_start", "unknown": "unknown"}[
        prior[2]
    ]


def _follow(points, start, end):
    # Only whole intervals after launch and before the last measured active time.
    # An unknown or a sampling gap before relief invalidates the wait estimate.
    outcome = "unknown"
    delay = None
    continuous = True
    previous = start
    for begin, finish, level in points:
        if finish > end:
            break
        if level == "unknown" or finish - previous > MAX_GAP:
            continuous = False
        if level == "pressure":
            outcome = "pressure"
        elif level == "clear" and continuous:
            if outcome != "pressure":
                outcome = "clear"
            if delay is None:
                delay = round(1000 * (finish - start))
        previous = finish
    if outcome == "clear" and (not continuous or end - previous > MAX_GAP):
        outcome = "unknown"
    return outcome, delay


def _measured_until(row):
    start = row["started_at_unix_s"]
    if not row["total_processes"] or row["state"] in (
        "abandoned",
        "cleanup_unverified",
    ):
        return None
    if row["state"] == "running":
        return start + row["elapsed_seconds"]
    if prediction.valid_interval(row, time.time()):
        return row["finished_at_unix_s"]
    return None


def compare(history, rows, points, *, window=None):
    opened, closed = window or (points[0][0], points[-1][1])
    before = {
        "status": "ok",
        "limited": False,
        "rows": [
            r
            for r in history
            if r["finished_at_unix_s"] is not None and r["finished_at_unix_s"] <= opened
        ],
    }
    starts = [p[0] for p in points]
    ends = [p[1] for p in points]
    costs = {}
    groups = {}
    excluded = 0
    for row in rows:
        start = row["started_at_unix_s"]
        if not opened <= start < closed:
            continue
        end = _measured_until(row)
        if end is None:
            excluded += 1
            continue
        key = row["source"], row["kind"]
        if key not in costs:
            costs[key] = classify(prediction.predict(before, *key))
        index = bisect_left(ends, start)
        decision = _decision(costs[key], start, points[index - 1] if index else None)
        group = groups.setdefault(
            (*key, decision),
            dict(
                source=key[0],
                kind=key[1],
                decision=decision,
                **dict.fromkeys(COUNTS, 0),
            ),
        )
        until = min(end, closed, start + HORIZON)
        after = points[bisect_left(starts, start) : bisect_right(ends, until)]
        outcome, delay = _follow(after, start, until)
        group["count"] += 1
        group[outcome] += 1
        if decision == "would_wait" and delay is not None:
            group["recovered"] += 1
            group["wait_ms_sum"] += delay
    return dict(groups=[groups[k] for k in sorted(groups)], excluded=excluded)
