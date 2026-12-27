"""Opt-in profile-local aggregates of completed public queue reads."""

import math
import os
import time
from contextlib import closing, contextmanager

from . import queue_windows as windows

_FILE = "history.sqlite3"
_SLOT = 900
_RETENTION = 30 * 86400
_OPERATIONS = ("overview", "workloads", "blockers", "capacity", "wait", "dashboard")

# Only fixed identifiers and numeric measurements cross the storage boundary.
_BASE_COLUMNS = f"""CREATE TABLE observations (
    slot INTEGER NOT NULL, operation TEXT NOT NULL CHECK(operation IN {_OPERATIONS}),
    oldest REAL NOT NULL, newest REAL NOT NULL, reads INTEGER NOT NULL,
    latency_ms REAL NOT NULL, max_latency_ms REAL NOT NULL,
    partial INTEGER NOT NULL, unknown INTEGER NOT NULL,
    busy INTEGER, waiting INTEGER, running_age INTEGER, waiting_age INTEGER,
    running_samples INTEGER NOT NULL, waiting_samples INTEGER NOT NULL,
    cpu_samples INTEGER NOT NULL, cpu_total REAL NOT NULL, cpu_peak REAL,
    ram_samples INTEGER NOT NULL, ram_free INTEGER,
    commit_samples INTEGER NOT NULL, commit_free INTEGER"""
_CONSTRAINTS = """,
    PRIMARY KEY(slot, operation)
) STRICT, WITHOUT ROWID"""
_GPU_COLUMNS = (
    "gpu_samples INTEGER NOT NULL DEFAULT 0",
    "gpu_total REAL NOT NULL DEFAULT 0",
    "gpu_peak REAL",
)
# SQLite ADD COLUMN inserts each definition before the table constraints.
_SCHEMA_051 = _BASE_COLUMNS + _CONSTRAINTS
_SCHEMA = ", ".join((_BASE_COLUMNS, *_GPU_COLUMNS)) + _CONSTRAINTS

_UPSERT = """INSERT INTO observations VALUES (
    :slot, :operation, :stamp, :stamp, 1, :ms, :ms, :partial, :unknown,
    :busy, :waiting, :running_age, :waiting_age,
    :running_age IS NOT NULL, :waiting_age IS NOT NULL,
    :cpu IS NOT NULL, coalesce(:cpu, 0), :cpu,
    :ram IS NOT NULL, :ram, :headroom IS NOT NULL, :headroom,
    :gpu IS NOT NULL, coalesce(:gpu, 0), :gpu
) ON CONFLICT(slot, operation) DO UPDATE SET
    oldest=min(oldest, :stamp), newest=max(newest, :stamp), reads=reads+1,
    latency_ms=latency_ms+:ms, max_latency_ms=max(max_latency_ms, :ms),
    partial=partial+:partial, unknown=unknown+:unknown,
    busy=coalesce(max(busy, :busy), busy, :busy),
    waiting=coalesce(max(waiting, :waiting), waiting, :waiting),
    running_age=coalesce(max(running_age, :running_age), running_age, :running_age),
    waiting_age=coalesce(max(waiting_age, :waiting_age), waiting_age, :waiting_age),
    running_samples=running_samples+excluded.running_samples,
    waiting_samples=waiting_samples+excluded.waiting_samples,
    cpu_samples=cpu_samples+excluded.cpu_samples, cpu_total=cpu_total+excluded.cpu_total,
    cpu_peak=coalesce(max(cpu_peak, :cpu), cpu_peak, :cpu),
    ram_samples=ram_samples+excluded.ram_samples,
    ram_free=coalesce(min(ram_free, :ram), ram_free, :ram),
    commit_samples=commit_samples+excluded.commit_samples,
    commit_free=coalesce(min(commit_free, :headroom), commit_free, :headroom),
    gpu_samples=gpu_samples+excluded.gpu_samples, gpu_total=gpu_total+excluded.gpu_total,
    gpu_peak=coalesce(max(gpu_peak, :gpu), gpu_peak, :gpu)
"""

_USAGE = """coalesce(sum(reads), 0) AS reads,
    round(sum(latency_ms)/sum(reads), 3) AS mean_latency_ms,
    round(max(max_latency_ms), 3) AS max_latency_ms"""
_TOTALS = f"""{_USAGE},
    coalesce(sum(reads) FILTER (WHERE operation = 'dashboard'), 0) AS dashboard_reads,
    coalesce(sum(reads) FILTER (WHERE operation <> 'dashboard'), 0) AS tool_reads,
    min(oldest) AS oldest_sample_unix_s, max(newest) AS newest_sample_unix_s,
    count(DISTINCT slot) AS sampled_slots,
    coalesce(sum(reads-partial-unknown), 0) AS occupancy_samples,
    coalesce(sum(partial), 0) AS partial, coalesce(sum(unknown), 0) AS unknown,
    max(busy) AS max_busy, max(waiting) AS max_waiting,
    coalesce(sum(running_samples), 0) AS running_age_samples,
    coalesce(sum(waiting_samples), 0) AS waiting_age_samples,
    max(running_age) AS max_running_age_s, max(waiting_age) AS max_waiting_age_s,
    coalesce(sum(cpu_samples), 0) AS cpu_samples,
    round(sum(cpu_total)/sum(cpu_samples), 1) AS mean_cpu_percent,
    max(cpu_peak) AS max_cpu_percent,
    coalesce(sum(ram_samples), 0) AS ram_samples, min(ram_free) AS min_available_ram_bytes,
    coalesce(sum(commit_samples), 0) AS commit_samples,
    min(commit_free) AS min_available_commit_bytes,
    coalesce(sum(gpu_samples), 0) AS gpu_samples,
    round(sum(gpu_total)/sum(gpu_samples), 1) AS mean_gpu_percent,
    max(gpu_peak) AS max_gpu_percent"""


def _check(policy, path):
    if policy.check_read(path) or policy.check_write(path):
        raise PermissionError


def _directory(policy, path):
    # data_dir need not exist yet. Validate the parent before creating each
    # component; never resolve through an existing junction or network share.
    try:
        return windows.expanded_directory(path)
    except FileNotFoundError:
        parent, _ = _directory(policy, path.parent)
        _check(policy, path)
        if parent != path.parent:
            _check(policy, parent / path.name)
        path.mkdir(exist_ok=True)
        return windows.expanded_directory(path)


@contextmanager
def _pinned_store(services):
    policy, source = services.policy, services.data_dir
    root, identity = _directory(policy, source)
    bases = (source,) if str(source) == str(root) else (source, root)
    for base in bases:
        _check(policy, base)
        _check(policy, base / _FILE)
    path = root / _FILE
    # Don't let SQLite recover, overwrite or unlink unexpected sidecars.
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            os.lstat(str(path) + suffix)
        except FileNotFoundError:
            continue
        raise ValueError
    try:
        stream = path.open("x+b", buffering=0)
    except FileExistsError:
        if not windows.regular(path.lstat()):
            raise ValueError
        stream = path.open("r+b", buffering=0)
    # Keep a non-delete-sharing handle open through the SQLite transaction.
    with stream:
        info = os.fstat(stream.fileno())
        if not windows.regular(info) or not os.path.samestat(info, path.lstat()):
            raise ValueError
        if info.st_size:
            # Header bytes 18 and 19 must both indicate rollback mode, not WAL.
            header = stream.read(20)
            if header[:16] != b"SQLite format 3\0" or header[18:] != b"\x01\x01":
                raise ValueError
        if any(windows.directory(base) != identity for base in bases):
            raise ValueError
        yield path, info.st_size == 0


@contextmanager
def _database(services):
    import sqlite3

    with (
        _pinned_store(services) as (path, empty),
        closing(sqlite3.connect(path, timeout=0.1)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA journal_mode=MEMORY")
        db.execute("BEGIN IMMEDIATE")
        inspect = "SELECT sql FROM sqlite_schema LIMIT 2"
        schema = [row[0] for row in db.execute(inspect)]
        if schema == [_SCHEMA_051]:
            # Constant defaults avoid copying rows. Keep the upgrade, retention
            # and the triggering read/write in the same rollback boundary.
            for column in _GPU_COLUMNS:
                db.execute(f"ALTER TABLE observations ADD COLUMN {column}")
            schema = [row[0] for row in db.execute(inspect)]
        if not schema and empty:
            db.execute(_SCHEMA)
        elif schema != [_SCHEMA]:
            raise ValueError
        now = time.time()
        # Use the slot index, but test the actual oldest timestamp. Never
        # split an aggregate or leak the expired part of a boundary row.
        cutoff = now - _RETENTION
        db.execute(
            "DELETE FROM observations WHERE slot <= ? AND oldest < ?",
            (cutoff, cutoff),
        )
        yield db, now


def _number(value, maximum, *, integer=True):
    if type(value) is int or (not integer and type(value) is float):
        if 0 <= value <= maximum:
            return value
    return None


def recording_enabled(services):
    try:
        return services.settings.get("history_enabled", False) is True
    except Exception:
        return False


def record(call, operation, result, rows, elapsed):
    """Project a reply and its full scan; never store the reply or any row."""
    try:
        services = call.services
        if (
            operation not in _OPERATIONS
            or not call.session_id
            or getattr(call, "interrupted", False)
            or not recording_enabled(services)
        ):
            return
        stamp = result["sampled_at_unix_s"]
        health = result["health"]
        if health not in ("ok", "partial", "unknown"):
            return

        def age(state):
            return max(
                (row["elapsed_seconds"] for row in rows if row["state"] == state),
                default=None,
            )

        sample = dict(
            operation=operation,
            slot=int(stamp) // _SLOT * _SLOT,
            stamp=stamp,
            ms=elapsed * 1000,
            partial=int(health == "partial"),
            unknown=int(health == "unknown"),
            busy=_number(result["busy"], 128) if health == "ok" else None,
            waiting=_number(result["waiting"], 128) if health == "ok" else None,
            running_age=_number(age("running"), stamp),
            waiting_age=_number(age("waiting"), stamp),
            cpu=_number(result.get("cpu_percent"), 100, integer=False),
            gpu=_number(result.get("gpu_percent"), 100, integer=False),
            ram=_number(result.get("available_ram_bytes"), 2**63 - 1),
            headroom=_number(result.get("available_commit_bytes"), 2**63 - 1),
        )
        with _database(services) as (db, now):
            if now - _RETENTION <= stamp <= now:
                # Also bound the store across backwards clock jumps.
                db.execute("DELETE FROM observations WHERE slot > ?", (now,))
                db.execute(_UPSERT, sample)
    except Exception:
        # Policy, settings and storage faults must not change a public read.
        return


def _metrics(row):
    data = dict(row)
    if any(
        v is not None and (type(v) not in (int, float) or not math.isfinite(v))
        for v in data.values()
    ):
        raise ValueError
    return data


def query(services, hours):
    if type(hours) is not int or not 1 <= hours <= 720:
        return {"error": "Use a whole number of hours from 1 to 720."}
    try:
        if services.settings.get("history_enabled", False) is not True:
            return {"status": "disabled"}
        width = math.ceil(hours * 3600 / (12 * _SLOT)) * _SLOT
        with _database(services) as (db, now):
            start = now - hours * 3600
            window = (start - _SLOT, now, start, now)
            source = (
                "FROM observations WHERE slot > ? AND slot <= ? "
                "AND oldest >= ? AND newest <= ?"
            )
            totals = _metrics(
                db.execute(f"SELECT {_TOTALS} {source}", window).fetchone()
            )
            operations = {}
            for row in db.execute(
                f"SELECT operation, {_USAGE} {source} GROUP BY operation", window
            ):
                values = dict(row)
                operation = values.pop("operation")
                if operation not in _OPERATIONS:
                    raise ValueError
                operations[operation] = _metrics(values)
            buckets = [
                _metrics(row)
                for row in db.execute(
                    f"SELECT slot / ? * ? AS start_unix_s, {_TOTALS} {source} "
                    "GROUP BY start_unix_s ORDER BY start_unix_s",
                    (width, width, *window),
                )
            ]
        return {
            "status": "ok" if totals["reads"] else "empty",
            "hours": hours,
            "as_of_unix_s": now,
            "slot_seconds": _SLOT,
            "bucket_seconds": width,
            "totals": totals,
            "operations": operations,
            "buckets": buckets,
        }
    except Exception:
        return {"status": "unavailable", "error": "Observation history unavailable."}
