"""Descriptive ranges for paired measurements, not prediction intervals."""

from statistics import median

MINIMUM = 3


def measured_range(values):
    ordered = sorted(values)
    return {"min": ordered[0], "median": median(ordered), "max": ordered[-1]}


def summarize(pairs, *, limited):
    result = {
        "samples": len(pairs),
        "minimum_samples": MINIMUM,
        "status": "incomplete" if limited else "insufficient_history",
        "startup_wait_s": None,
        "execution_s": None,
        "total_s": None,
    }
    if limited or len(pairs) < MINIMUM:
        return result
    # The slowest startup and slowest execution may be different jobs.
    return {
        **result,
        "status": "estimated",
        "startup_wait_s": measured_range(wait for wait, _ in pairs),
        "execution_s": measured_range(elapsed for _, elapsed in pairs),
        "total_s": measured_range(wait + elapsed for wait, elapsed in pairs),
    }
