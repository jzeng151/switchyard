"""Explicit foreground observation. Never imported by a workload supervisor."""

import json
import os
import re
import time

if __package__:
    from . import direct, queue_windows as windows, shadow
else:
    import direct
    import queue_windows as windows
    import shadow

_PERIOD = 0.4
_FILE = "shadow.json"
_NOTICE = (
    "Last completed observation only. Jobs started directly. Pressure is machine-wide, "
    "not evidence of which job caused it. Wait totals count only observed recovery, "
    "not time saved. Missing observations are not evidence of idle capacity."
)


def _encode(token, result):
    return json.dumps([token, result], allow_nan=False, sort_keys=True).encode("ascii")


def _validate(result):
    if set(result) != {
        "opened",
        "closed",
        "groups",
        "excluded",
        "samples",
        "missing_samples",
    }:
        raise ValueError
    opened, closed = result["opened"], result["closed"]
    if not (
        type(opened) is int
        and type(closed) is int
        and 0 < opened < closed
        and 2 <= closed - opened <= shadow.MAX_SECONDS
    ):
        raise ValueError
    for key in ("samples", "missing_samples", "excluded"):
        if type(result[key]) is not int or result[key] < 0:
            raise ValueError
    if (
        not 0 <= result["missing_samples"] <= result["samples"] <= 10000
        or not result["samples"]
    ):
        raise ValueError
    if type(result["groups"]) is not list:
        raise ValueError
    total = result["excluded"]
    seen = set()
    for group in result["groups"]:
        if set(group) != {"source", "kind", "decision", *shadow.COUNTS}:
            raise ValueError
        direct.check_kind(group["source"], group["kind"])
        key = group["source"], group["kind"], group["decision"]
        if key in seen or group["decision"] not in shadow.DECISIONS:
            raise ValueError
        seen.add(key)
        if any(type(group[k]) is not int or group[k] < 0 for k in shadow.COUNTS):
            raise ValueError
        count, recovered = group["count"], group["recovered"]
        if (
            count < 1
            or sum(group[k] for k in shadow.OUTCOMES) != count
            or recovered > count
            or (group["decision"] != "would_wait" and recovered)
            or group["wait_ms_sum"] > recovered * shadow.HORIZON * 1000
        ):
            raise ValueError
        total += count
    if total > 1024:
        raise ValueError


def _load(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return None, None
    raw = windows.read(path)
    token, result = json.loads(raw)
    if not re.fullmatch("[0-9a-f]{32}", token) or raw != _encode(token, result):
        raise ValueError
    _validate(result)
    return token, result


def _public(result):
    return {"status": "ok", **result, "advisory": _NOTICE}


def read(data, policy, *, stopped=lambda: False):
    """Read just the consent and last aggregate, not the potentially large direct history."""
    root = data / "direct"
    path = root / _FILE
    try:
        paths = (data, root, root / "enabled", path)
        if any(policy.check_read(p) for p in paths):
            raise PermissionError
        token = direct._consent(root)
        if not token:
            return {"status": "disabled"}
        if policy.check_read(root / token) or stopped():
            raise PermissionError
        identity = direct._child(root / token)
        recorded, result = _load(path)
        if (
            any(policy.check_read(p) for p in (*paths, root / token))
            or stopped()
            or direct._consent(root) != token
            or direct._child(root / token) != identity
        ):
            raise ValueError
        if recorded != token:
            return {"status": "empty"}
        age = time.time() - result["closed"]
        if age < 0:
            raise ValueError
        if age > direct.WINDOW_DAYS * 86400:
            return {"status": "expired"}
        return _public(result)
    except Exception:
        return {"status": "unavailable"}


def _validate_evidence(rows, now):
    # A clock correction *before* sampling escapes the monotonic drift check.
    # Never let prior work fall inside the new window or use future evidence.
    for row in rows:
        start = row["started_at_unix_s"]
        end = row["finished_at_unix_s"]
        if end is None:
            end = start + row["elapsed_seconds"]
        if start >= now or end > now:
            raise ValueError("Tracking evidence ahead of observer clock")


def _sample(seconds, current, ready, history):
    points = []
    origin = time.monotonic()
    opened = time.time()
    _validate_evidence(history, opened)
    deadline = origin + seconds
    while time.monotonic() < deadline:
        current()
        tick = time.monotonic()
        if tick >= deadline:
            break
        begin = time.time()
        try:
            level = shadow.pressure(windows.headroom())
        except Exception:
            level = "unknown"
        finish = time.time()
        if (
            begin < (points[-1][1] if points else opened)
            or finish < begin
            or abs((finish - opened) - (time.monotonic() - origin)) > 0.25
        ):
            raise ValueError("Clock changed")
        if time.monotonic() > deadline:
            break
        if finish - begin > shadow.MAX_GAP:
            level = "unknown"
        points.append((begin, finish, level))
        if len(points) == 1:
            ready()
        time.sleep(max(0, min(tick + _PERIOD, deadline) - time.monotonic()))
    if not points or abs(time.time() - opened - seconds) > 0.25:
        raise ValueError("Unreliable clock or suspended observer")
    return opened, opened + seconds, points


def capture(data, policy, seconds, *, ready=lambda: None):
    if type(seconds) is not int or not 2 <= seconds <= shadow.MAX_SECONDS:
        raise ValueError
    token = direct.generation(data)
    if not token:
        raise ValueError("Enable direct tracking first")

    def current():
        if direct.generation(data) != token:
            raise ValueError("Consent changed")

    def snapshot():
        current()
        view = direct.observe(data, policy)
        if view["status"] != "ok" or view["limited"]:
            raise ValueError("Incomplete tracking evidence")
        current()
        return view["rows"]

    root = data / "direct"
    # One observer at a time. Delete on close, including abrupt process exit.
    # Neither workloads nor report readers take this lock.
    guard = os.open(
        root / "shadow.lock", os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_TEMPORARY
    )
    try:
        history = snapshot()
        opened, closed, points = _sample(seconds, current, ready, history)
        rows = snapshot()
        _validate_evidence(rows, time.time())
        result = shadow.compare(history, rows, points, window=(opened, closed))
        result.update(
            opened=int(opened),
            closed=int(opened) + seconds,
            samples=len(points),
            missing_samples=sum(p[2] == "unknown" for p in points),
        )
        _validate(result)
        with direct._writing(root, token) as series:
            if series is None:
                raise ValueError("Consent changed")
            path = root / _FILE
            previous, _ = _load(path)
            direct._publish(path, _encode(token, result), replace=previous is not None)
        current()
        return _public(result)
    finally:
        os.close(guard)
