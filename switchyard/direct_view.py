"""Public profile totals from validated, opt-in measurements only."""

from collections import defaultdict

from .direct import WINDOW_DAYS


def _samples(group, field, reduce):
    measured = [row[field] for row in group if row[field] is not None]
    return (reduce(measured) if measured else None), len(measured)


def _group(key, records):
    source, kind, state = key
    cpu, cpu_count = _samples(records, "cpu_seconds", sum)
    peak, peak_count = _samples(records, "peak_commit_bytes", max)
    processes, process_count = _samples(records, "total_processes", sum)
    return {
        "source": source,
        "kind": kind,
        "state": state,
        "count": len(records),
        "elapsed_seconds_sum": sum(r["elapsed_seconds"] for r in records),
        "cpu_seconds_sum": cpu,
        "cpu_samples": cpu_count,
        "max_peak_commit_bytes": peak,
        "peak_samples": peak_count,
        "total_processes_sum": processes,
        "process_samples": process_count,
    }


def summarize(snapshot):
    if snapshot["status"] != "ok":
        return {"status": snapshot["status"]}
    grouped = defaultdict(list)
    for row in snapshot["rows"]:
        grouped[row["source"], row["kind"], row["state"]].append(row)
    return {
        "status": "ok",
        "limited": snapshot["limited"],
        "window_days": WINDOW_DAYS,
        "running": sum(row["state"] == "running" for row in snapshot["rows"]),
        "groups": [_group(key, grouped[key]) for key in sorted(grouped)],
        "advisory": (
            "Only opted-in Switchyard checks and wrapped terminal commands in this profile. "
            "Running counts are observed, not machine occupancy. CPU and elapsed seconds "
            "are cumulative; the largest commit peak is not current RAM use."
        ),
    }
