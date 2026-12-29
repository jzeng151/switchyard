"""Advisory headroom for a direct check. Never initiate work or reserve a slot."""

import time

from . import peer

MIN_BYTES = 4 * 1024**3
CPU_LIMIT = 80


def _decision(local, remote):
    cpu = local["cpu_percent"]
    ram = local["available_ram_bytes"]
    commit = local["available_commit_bytes"]
    if None in (cpu, ram, commit):
        return (
            "unknown",
            "Windows measurements are incomplete. Check capacity again later.",
        )
    pressure = []
    if cpu >= CPU_LIMIT:
        pressure.append("CPU at or above 80%")
    if ram < MIN_BYTES:
        pressure.append("less than 4 GiB available RAM")
    if commit < MIN_BYTES:
        pressure.append("less than 4 GiB commit headroom")
    if not pressure:
        return (
            "windows",
            "Windows has CPU, RAM and commit headroom. Prefer the configured local worktree.",
        )

    reason = "Windows: " + ", ".join(pressure) + ". "
    if (
        remote["status"] == "fresh"
        and remote["heavy_busy"] is False
        and remote["cpu_percent"] is not None
        and remote["cpu_percent"] < CPU_LIMIT
        and remote["available_ram_bytes"] >= MIN_BYTES
    ):
        return (
            "consider_cachymain",
            reason
            + "Check Linux compatibility, revision and permission separately before choosing CachyMain.",
        )
    return "wait", reason + "No confirmed alternative. Recheck headroom later."


def advise(local, remote, started):
    # A slow selection recheck or a suspended host can age either sample.
    now = time.time()
    if not 0 <= time.monotonic() - started <= 5:
        local = dict.fromkeys(local)
    if remote["status"] == "fresh":
        age = int(now) - remote["sampled_at_unix_s"]
        if age < 0:
            remote = {"status": "unavailable"}
        elif age > peer.MAX_AGE_SECONDS:
            remote = {"status": "stale", "age_seconds": age}
        else:
            remote = {**remote, "age_seconds": age}
    choice, reason = _decision(local, remote)
    return {
        "recommendation": choice,
        "reason": reason,
        "as_of_unix_s": int(now),
        "windows": local,
        "cachymain": remote,
        "advisory": "Resource snapshot only, not a speed prediction, reservation or approval. No work started or transferred. Check for duplicates separately.",
    }
