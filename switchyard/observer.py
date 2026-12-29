"""Advisory heavy-queue views. Private ticket data never leaves snapshot()."""

import json
import math
import os
import re
import time
from dataclasses import dataclass
from hashlib import blake2s
from pathlib import Path

from . import registry
from . import queue_windows as windows

SLOTS = 4
_KEY = os.urandom(32)
_TICKET = re.compile(r"(\d{20})-(\d+)\.json")


@dataclass(frozen=True)
class _Ticket:
    name: str
    repo: str
    lane: str
    exclusive: bool
    since: float
    running: float
    checkout_root: str
    checkout_admin: str


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _checkout_id(value):
    # Canonical Windows stat dev:ino, never a path. The helper omits zero inodes.
    if not isinstance(value, str):
        return ""
    match = re.fullmatch(r"(0|[1-9][0-9]{0,19}):([1-9][0-9]{0,38})", value)
    if not match or int(match[1]) >= 2**64 or int(match[2]) >= 2**128:
        return ""
    return value


def _ticket(path, match):
    record = json.loads(windows.read(path).decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(record, dict):
        raise ValueError
    repo, lane = record.get("repo"), record.get("lane", "")
    since, running = record.get("since"), record.get("running")
    created, pid = map(int, match.groups())
    now = time.time()
    if not (
        isinstance(repo, str)
        and isinstance(lane, str)
        and isinstance(record.get("exclusive"), bool)
        and type(since) in (float, int)
        and 0 < since <= now
        and type(running) in (float, int)
        and (running == 0 or since <= running <= now)
        and created <= time.time_ns()
        and windows.live(pid, created, since)
    ):
        raise ValueError
    return _Ticket(
        path.name,
        repo,
        lane,
        record["exclusive"],
        since,
        running,
        _checkout_id(record.get("checkout_root")),
        _checkout_id(record.get("checkout_admin")),
    )


def _scan(policy, stopped):
    override = os.getenv("HEAVY_QUEUE_DIR")
    source = (
        Path(override) if override else Path(os.environ["LOCALAPPDATA"], "heavy-queue")
    )
    root, identity = windows.expanded_directory(source)
    roots = (root,) if str(root) == str(source) else (source, root)
    if any(policy.check_read(base) for base in roots):
        raise PermissionError
    tickets = []
    health = "ok"
    with os.scandir(root) as entries:
        for index, entry in enumerate(entries):
            if stopped and stopped():
                return None  # Discard the scan, not a queue health change.
            if index >= 128:
                return "unknown", []
            match = _TICKET.fullmatch(entry.name)
            if not match:
                continue
            # The helper matches decimal digits but writes only ASCII.
            if not entry.name.isascii():
                health = "partial"
                continue
            try:
                path = root / entry.name
                if not windows.regular(path.lstat()) or any(
                    policy.check_read(base / entry.name) for base in roots
                ):
                    raise PermissionError
                tickets.append(_ticket(path, match))
            except (OSError, ValueError, RecursionError):
                health = "partial"
    if any(identity != windows.directory(base) for base in roots):
        return "unknown", []
    return health, sorted(tickets, key=lambda t: t.name)


def _aliases(settings):
    # Compare strings, never look up a path supplied by a ticket.
    try:
        _, projects = registry.load(settings)
        return {
            (p.path / ".git").as_posix().lower(): p.name for p in projects if p.name
        }
    except Exception:
        return {}


def _distinct(left, right):
    return bool(left and right and left != right)


def _conflicts(a, b):
    if a.repo != b.repo:
        return False
    if a.exclusive or b.exclusive:
        return True
    if a.lane or b.lane:
        return not _distinct(a.lane, b.lane)
    return not (
        _distinct(a.checkout_root, b.checkout_root)
        and _distinct(a.checkout_admin, b.checkout_admin)
    )


def _reason(me, active, ahead, now):
    # Mirror oldest-eligible ordering, not FIFO across independent projects.
    if not active:
        return "older_eligible" if ahead else "unknown"
    if len(active) >= SLOTS:
        return "slot_ceiling"
    if me.exclusive or not me.repo:
        return "exclusive"
    for other in active:
        if other.exclusive or not other.repo:
            return "exclusive"
        if _conflicts(me, other):
            return "repo_conflict"
    for older, eligible in ahead:
        if not older.repo or (older.exclusive and (_conflicts(me, older) or eligible)):
            return "older_exclusive"
        if _conflicts(me, older):
            return "older_conflict"
        if eligible:
            return "older_eligible"
    try:
        settle = float(os.getenv("HEAVY_SETTLE_S", "8"))
    except ValueError:
        return "unknown"
    if not math.isfinite(settle) or settle < 0:
        return "unknown"
    if now - max(t.running for t in active) < settle:
        return "settling"
    return "resource_sample_unknown"


def _explain(tickets, rows, health, now):
    active = [t for t in tickets if t.running]
    ahead = []
    for ticket, row in zip(tickets, rows):
        if ticket.running:
            continue
        row["inferred_blocker"] = (
            _reason(ticket, active, ahead, now) if health == "ok" else "unknown"
        )
        # A queued exclusive can drain the host even while its repo is busy,
        # but not while it is behind a conflicting waiter of its own.
        eligible = (
            ticket.exclusive or not any(_conflicts(ticket, t) for t in active)
        ) and not any(_conflicts(ticket, t) for t, _ in ahead)
        ahead.append((ticket, eligible))


@dataclass
class Snapshot:
    overview: dict
    rows: list[dict]

    def capacity(self):
        return {**self.overview, **windows.resources()}

    def page(self, state=None, project=None, limit=20):
        if (
            state not in (None, "running", "waiting")
            or (
                project is not None
                and (
                    not isinstance(project, str)
                    or not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", project)
                )
            )
            or type(limit) is not int
            or not 1 <= limit <= 50
        ):
            return {
                "error": "Use running or waiting, a project alias and a limit of 1 to 50."
            }
        rows = [
            row
            for row in self.rows
            if (not state or row["state"] == state)
            and (not project or row["project"] == project)
        ]
        return {**self.overview, "rows": rows[:limit], "limited": len(rows) > limit}


def _token(health, rows):
    # Include the whole queue, even rows outside this page. No clock, resource
    # samples or helper text. Settling can expire without a ticket changing.
    changes = []
    for row in rows:
        reason = row.get("inferred_blocker")
        if reason == "settling":
            reason = "resource_sample_unknown"
        changes.append((row["id"], row["state"], row["project"], reason))
    data = json.dumps([health, changes]).encode()
    return "q-" + blake2s(data, key=_KEY, digest_size=12).hexdigest()


def snapshot(services, stopped=None):
    """One bounded observation, with no host paths or owner identifiers."""
    try:
        scan = _scan(services.policy, stopped)
    except Exception:
        # Includes host policy errors, which can contain private text.
        scan = "unknown", []
    if scan is None:
        return None
    health, tickets = scan
    aliases = _aliases(services.settings)
    now = time.time()
    rows = [
        {
            "id": "w-" + blake2s(t.name.encode(), key=_KEY, digest_size=10).hexdigest(),
            "state": "running" if t.running else "waiting",
            "elapsed_seconds": max(0, int(now - (t.running or t.since))),
            "project": aliases.get(t.repo.replace("\\", "/").lower()),
        }
        for t in tickets
    ]
    _explain(tickets, rows, health, now)
    return Snapshot(_overview(health, _token(health, rows), now, tickets), rows)


def _overview(health, token, now, tickets):
    busy = sum(bool(t.running) for t in tickets)
    return {
        "health": health,
        "token": token,
        "sampled_at_unix_s": now,
        "slot_ceiling": SLOTS,
        "busy": busy if health == "ok" else None,
        "free": max(0, SLOTS - busy) if health == "ok" else None,
        "waiting": len(tickets) - busy if health == "ok" else None,
        "advisory": "Legacy queue tickets only. Direct work is invisible; free slots do not mean an idle machine or permission to run.",
    }


def wait(call, token, timeout_seconds):
    """Return the public reply and only its accepted scan's rows for metrics."""
    if not isinstance(token, str) or not re.fullmatch(r"q-[a-f0-9]{24}", token):
        return {"error": "Supply the token from switchyard_overview."}, []
    if type(timeout_seconds) not in (int, float) or not 0 <= timeout_seconds <= 30:
        return {"error": "Use a timeout from 0 to 30 seconds."}, []
    deadline = time.monotonic() + timeout_seconds

    def stopped():
        return call.interrupted or (
            timeout_seconds > 0 and time.monotonic() >= deadline
        )

    last = None
    while not stopped():
        view = snapshot(call.services, stopped)
        if view is None or stopped():
            break
        current = view.overview
        if token != current["token"]:
            return {**current, "outcome": "changed"}, view.rows
        last = view
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(remaining, 0.4))
    if call.interrupted:
        return {"error": "Wait interrupted"}, []
    if last is None:
        last = Snapshot(_overview("unknown", token, time.time(), []), [])
    return {**last.overview, "outcome": "timeout"}, last.rows
