"""Observation history with disposable profile storage and a private queue."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import _winapi
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

import switchyard as sy
from switchyard import queue_windows

# Frozen on-disk definition, independent of the current plugin's schema.
SCHEMA_051 = """CREATE TABLE observations (
    slot INTEGER NOT NULL, operation TEXT NOT NULL CHECK(operation IN ('overview', 'workloads', 'blockers', 'capacity', 'wait', 'dashboard')),
    oldest REAL NOT NULL, newest REAL NOT NULL, reads INTEGER NOT NULL,
    latency_ms REAL NOT NULL, max_latency_ms REAL NOT NULL,
    partial INTEGER NOT NULL, unknown INTEGER NOT NULL,
    busy INTEGER, waiting INTEGER, running_age INTEGER, waiting_age INTEGER,
    running_samples INTEGER NOT NULL, waiting_samples INTEGER NOT NULL,
    cpu_samples INTEGER NOT NULL, cpu_total REAL NOT NULL, cpu_peak REAL,
    ram_samples INTEGER NOT NULL, ram_free INTEGER,
    commit_samples INTEGER NOT NULL, commit_free INTEGER,
    PRIMARY KEY(slot, operation)
) STRICT, WITHOUT ROWID"""


def local_call(data):
    return SimpleNamespace(
        session_id="PRIVATE-session",
        interrupted=False,
        services=SimpleNamespace(
            settings={"history_enabled": True},
            host_settings={"terminal.backend": "local"},
            policy=SimpleNamespace(
                check_read=lambda p: None, check_write=lambda p: None
            ),
            data_dir=Path(data),
        ),
    )


class History(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / "private-queue"
        self.queue.mkdir()
        self.enterContext(patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.queue)))
        self.data = self.root / "plugin-data/switchyard"
        self.db = self.data / "history.sqlite3"
        self.call = local_call(self.data)

    def restart_query(self, now):
        child = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                "import json, sys, time, switchyard as sy; "
                "from tests.test_history import local_call; "
                "time.time = lambda: float(sys.argv[2]); "
                "print(json.dumps(sy.switchyard_history(local_call(sys.argv[1]), 720)))",
                str(self.data),
                str(now),
            ],
            cwd=Path(__file__).resolve().parents[1],
            timeout=15,
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(child.stdout)

    def stored(self):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute("SELECT count(*), min(oldest) FROM observations")
            return row.fetchone()

    def test_cutoff_and_restart_drop_mixed_rows_not_exact_boundary(self):
        with patch.object(time, "time", return_value=1800000001) as clock:
            sy.switchyard_overview(self.call)
            clock.return_value = 1800000060
            sy.switchyard_workloads(self.call)
            clock.return_value = 1800000061
            sy.switchyard_overview(self.call)
            self.assertEqual(self.stored(), (2, 1800000001))
            clock.return_value = 1802592060
            self.assertEqual(sy.switchyard_history(self.call, 1)["status"], "empty")
            self.assertEqual(self.stored(), (1, 1800000060))
            sy.switchyard_overview(self.call)
            self.assertEqual(sy.switchyard_history(self.call, 1)["totals"]["reads"], 1)
        history = self.restart_query(1802592060)
        self.assertEqual(history["totals"]["reads"], 2)
        self.assertEqual(history["totals"]["oldest_sample_unix_s"], 1800000060)
        self.assertEqual(history["totals"]["newest_sample_unix_s"], 1802592060)
        later = self.restart_query(1802592060.25)
        self.assertEqual(later["totals"]["reads"], 1)
        self.assertEqual(self.stored(), (1, 1802592060))
        with patch.object(time, "time", return_value=1805184061):
            sy.switchyard_overview(self.call)
            self.assertEqual(self.stored(), (1, 1805184061))

    def test_bounded_trends_and_no_interpolation(self):
        with patch.object(time, "time", return_value=1800000000) as clock:
            for _ in range(40):
                sy.switchyard_overview(self.call)
            self.assertEqual(self.stored(), (1, 1800000000))
            for hour in range(1, 25):
                clock.return_value = 1800000000 + 3600 * hour
                sy.switchyard_overview(self.call)
            history = sy.switchyard_history(self.call)
            self.assertEqual(history["totals"]["reads"], 64)
            self.assertEqual(history["totals"]["sampled_slots"], 25)
            self.assertEqual(history["slot_seconds"], 900)
            self.assertEqual(history["bucket_seconds"], 7200)
            buckets = history["buckets"]
            self.assertLessEqual(len(buckets), 13)
            self.assertEqual(sum(b["reads"] for b in buckets), 64)
            self.assertEqual(buckets[0]["start_unix_s"], 1800000000)
            self.assertEqual(buckets[0]["reads"], 41)
            self.assertEqual(buckets[-1]["reads"], 1)
            recent = sy.switchyard_history(self.call, 1)
            self.assertEqual(recent["totals"]["reads"], 2)
            self.assertEqual([b["reads"] for b in recent["buckets"]], [1, 1])
            # A backward clock must not expose a sample from the future.
            clock.return_value -= 1
            self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 63)

    def test_dashboard_and_tool_reads_partition_each_interval(self):
        with patch.object(time, "time", return_value=1800000000) as clock:
            empty = sy.switchyard_history(self.call)["totals"]
            self.assertIn("dashboard_reads", empty)
            self.assertEqual((empty["dashboard_reads"], empty["tool_reads"]), (0, 0))
            sy.shared_workloads(self.call, {})
            sy.shared_workloads(self.call, {})
            clock.return_value += 900
            token = sy.switchyard_overview(self.call)["token"]
            sy.switchyard_wait(self.call, token, 0)
            sy.switchyard_workloads(self.call)
            clock.return_value += 900
            sy.shared_workloads(self.call, {})
            sy.switchyard_capacity(self.call)
            sy.switchyard_blockers(self.call)
            history = sy.switchyard_history(self.call, 1)
        self.assertEqual(
            [
                (row["dashboard_reads"], row["tool_reads"], row["reads"])
                for row in [history["totals"], *history["buckets"]]
            ],
            [(3, 5, 8), (2, 0, 2), (0, 3, 3), (1, 2, 3)],
        )
        for stats in history["operations"].values():
            self.assertEqual(set(stats), {"reads", "mean_latency_ms", "max_latency_ms"})

    def test_opt_in_and_invalid_calls_do_not_touch_storage(self):
        settings = self.call.services.settings
        settings.clear()
        for value in (None, False, "true", 1, [True]):
            with self.subTest(value=value):
                if value is not None:
                    settings["history_enabled"] = value
                self.assertEqual(
                    sy.switchyard_history(self.call), {"status": "disabled"}
                )
                self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
        settings["history_enabled"] = True
        for bad in (None, True, 1.0, 0, -1, "24", float("inf"), 721, {}, []):
            self.assertIn("error", sy.switchyard_history(self.call, bad))
        self.assertIn("error", sy.switchyard_workloads(self.call, limit=True))
        self.assertIn("error", sy.switchyard_blockers(self.call, project=".."))
        self.assertIn("error", sy.switchyard_wait(self.call, "PRIVATE"))
        for session, interrupted, backend in (
            ("", False, "local"),
            ("test", True, "local"),
            ("test", False, "ssh"),
        ):
            self.call.session_id = session
            self.call.interrupted = interrupted
            self.call.services.host_settings["terminal.backend"] = backend
            self.assertIn("error", sy.switchyard_history(self.call))
            self.assertIn("error", sy.switchyard_capacity(self.call))
            self.assertIn("error", sy.shared_workloads(self.call, {}))
        self.assertFalse(self.data.exists())

    def test_wait_requires_opt_in_at_start_and_completion(self):
        self.call.services.settings.clear()
        token = sy.switchyard_overview(self.call)["token"]

        def fail(*args):
            raise RuntimeError("settings unavailable")

        enabled = {"history_enabled": True}
        denied = (
            {"history_enabled": False},
            {"history_enabled": 1},
            {},
            SimpleNamespace(get=fail),
        )
        cases = [(start, enabled) for start in denied]
        cases.extend((enabled, end) for end in denied)
        cases.append((enabled, enabled))
        for index, (start, end) in enumerate(cases):
            with self.subTest(start=start, end=end):
                call = local_call(self.root / f"wait-{index}")
                call.services.settings = start

                def advance(seconds):
                    clock.return_value += seconds
                    # Change settings during the final sleep, after the last scan.
                    if clock.return_value >= 1.2:
                        call.services.settings = end

                with (
                    patch.object(time, "monotonic", return_value=0) as clock,
                    patch.object(time, "sleep", advance),
                ):
                    waited = sy.switchyard_wait(call, token, 1.2)
                self.assertIs(call.services.settings, end)
                self.assertEqual(waited["outcome"], "timeout")
                self.assertEqual(waited["token"], token)
                self.assertEqual(waited["busy"], 0)
                if start is enabled and end is enabled:
                    history = sy.switchyard_history(call)
                    self.assertEqual(history["operations"]["wait"]["reads"], 1)
                else:
                    self.assertFalse(call.services.data_dir.exists())

    def test_enabling_during_scan_does_not_record_the_current_view(self):
        scandir = os.scandir
        for read, args in (
            (sy.switchyard_overview, ()),
            (sy.switchyard_workloads, ()),
            (sy.switchyard_blockers, ()),
            (sy.switchyard_capacity, ()),
            (sy.shared_workloads, ({},)),
        ):
            with self.subTest(read=read.__name__):
                call = local_call(self.root / read.__name__)
                call.services.settings["history_enabled"] = False

                def enable(path):
                    call.services.settings["history_enabled"] = True
                    return scandir(path)

                with patch.object(os, "scandir", side_effect=enable) as scans:
                    result = read(call, *args)
                scans.assert_called_once_with(self.queue.resolve())
                self.assertEqual(result["busy"], 0)
                self.assertFalse(call.services.data_dir.exists())

    def test_one_read_for_many_wait_polls_and_none_on_interrupt(self):
        self.call.services.settings["history_enabled"] = False
        token = sy.switchyard_overview(self.call)["token"]
        self.call.services.settings["history_enabled"] = True

        def advance(seconds):
            clock.return_value += seconds

        with (
            patch.object(time, "monotonic", return_value=1) as clock,
            patch.object(time, "sleep", advance),
            patch.object(os, "scandir", wraps=os.scandir) as scans,
        ):
            waited = sy.switchyard_wait(self.call, token, 1)
            self.assertEqual(waited["outcome"], "timeout")
            paths = [args[0] for args, _ in scans.call_args_list]
            self.assertEqual(paths.count(self.queue.resolve()), 3)
        with patch.object(
            time, "sleep", lambda _: setattr(self.call, "interrupted", True)
        ):
            interrupted = sy.switchyard_wait(self.call, token, 1)
        self.assertEqual(interrupted, {"error": "Wait interrupted"})
        self.call.interrupted = False
        history = sy.switchyard_history(self.call)
        self.assertEqual(history["totals"]["reads"], 1)
        self.assertEqual(history["operations"]["wait"]["reads"], 1)
        self.assertEqual(
            history["totals"]["oldest_sample_unix_s"], waited["sampled_at_unix_s"]
        )

    def test_full_queue_ages_and_privacy_even_on_filtered_reads_and_wait(self):
        project = self.root / "PRIVATE-repository"
        self.call.services.settings["projects"] = [
            {"name": "privatealias", "path": str(project), "recipes": ["unittest"]}
        ]
        now = time.time()
        names = []
        for i, age in enumerate((12, 23, 42)):
            path = self.queue / f"{time.time_ns():020}-{os.getpid()}.json"
            ticket = dict(
                since=now - age,
                running=now - age if i == 1 else 0,
                repo=(project / ".git").as_posix(),
                exclusive=False,
                lane="PRIVATE-lane",
                what="PRIVATE-command --log PRIVATE-text",
                checkout_admin="1:909090909090909",
                checkout_root="1:808080808080808",
            )
            path.write_text(json.dumps(ticket))
            names.append(path.name)
        with (
            patch.object(time, "time", return_value=now),
            patch.object(os, "scandir", wraps=os.scandir) as scans,
            patch.object(queue_windows, "resources") as cpu,
        ):
            page = sy.switchyard_blockers(self.call, project="privatealias", limit=1)
            self.assertTrue(page["limited"])
            self.assertEqual(page["rows"][0]["elapsed_seconds"], 12)
            first = sy.switchyard_history(self.call)["totals"]
            self.assertEqual(first["max_waiting_age_s"], 42)
            self.assertEqual(first["max_running_age_s"], 23)
            waited = sy.switchyard_wait(self.call, page["token"], 0)
            self.assertEqual(waited["outcome"], "timeout")
            self.assertNotIn("rows", waited)
            history = sy.switchyard_history(self.call)
            paths = [args[0] for args, _ in scans.call_args_list]
            self.assertEqual(paths.count(self.queue.resolve()), 2)
            cpu.assert_not_called()
        self.assertEqual(history["totals"]["waiting_age_samples"], 2)
        self.assertEqual(history["totals"]["running_age_samples"], 2)
        self.assertEqual(history["totals"]["max_waiting"], 2)
        for needle in (
            "PRIVATE",
            "privatealias",
            str(self.root),
            "909090909090909",
            "808080808080808",
            page["token"],
            page["rows"][0]["id"],
            *names,
        ):
            self.assertNotIn(needle, json.dumps(history))
            self.assertNotIn(needle.encode(), self.db.read_bytes())

    def test_missing_partial_and_zero_are_distinct_and_resources_reused(self):
        bad = self.queue / f"{time.time_ns():020}-{os.getpid()}.json"
        bad.write_bytes(b"PRIVATE-invalid")
        sample = dict(
            cpu_percent=None, available_ram_bytes=0, available_commit_bytes=None
        )
        measured = dict(
            cpu_percent=0, available_ram_bytes=50, available_commit_bytes=30
        )
        with (
            patch.object(
                queue_windows,
                "resources",
                side_effect=[sample, measured, dict(measured, cpu_percent=80)],
            ) as resources,
            patch.object(
                time, "perf_counter", side_effect=[1, 1.125, 2, 2.5, 3, 3.25, 4, 4.25]
            ),
        ):
            capacity = sy.switchyard_capacity(self.call)
            self.assertEqual(capacity["health"], "partial")
            first = sy.switchyard_history(self.call)["totals"]
            self.assertEqual((first["occupancy_samples"], first["partial"]), (0, 1))
            self.assertIsNone(first["max_busy"])
            self.assertIsNone(first["mean_cpu_percent"])
            self.assertIsNone(first["min_available_commit_bytes"])
            self.assertEqual(first["min_available_ram_bytes"], 0)
            with patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.root / "missing")):
                dashboard = sy.shared_workloads(self.call, {"owner": "PRIVATE"})
            self.assertEqual(dashboard["health"], "unknown")
            bad.unlink()
            sy.switchyard_overview(self.call)
            sy.switchyard_capacity(self.call)
            self.assertEqual(resources.call_count, 3)
        history = sy.switchyard_history(self.call)
        t = history["totals"]
        self.assertEqual((t["reads"], t["partial"], t["unknown"]), (4, 1, 1))
        self.assertEqual(
            (t["occupancy_samples"], t["max_busy"], t["max_waiting"]), (2, 0, 0)
        )
        self.assertIsNone(t["max_running_age_s"])
        self.assertIsNone(t["max_waiting_age_s"])
        self.assertEqual((t["ram_samples"], t["min_available_ram_bytes"]), (3, 0))
        self.assertEqual(
            (t["commit_samples"], t["min_available_commit_bytes"]), (2, 30)
        )
        self.assertEqual(
            (t["cpu_samples"], t["mean_cpu_percent"], t["max_cpu_percent"]), (2, 40, 80)
        )
        self.assertEqual((t["gpu_samples"], t["mean_gpu_percent"]), (0, None))
        self.assertEqual(
            history["operations"]["capacity"],
            {"reads": 2, "mean_latency_ms": 187.5, "max_latency_ms": 250},
        )
        self.assertEqual(t["max_latency_ms"], 500)
        self.assertEqual(t["mean_latency_ms"], 281.25)

    def test_gpu_coverage_uses_measured_reads_not_intervals_or_missing_values(self):
        readings = iter([0.0, None, 30.0, 90.0, 20.0, None])
        module = SimpleNamespace(gpu_percent=lambda: next(readings))
        with (
            patch.dict(sys.modules, {"switchyard.gpu_windows": module}),
            patch.object(time, "time", return_value=1800000000) as clock,
        ):
            sy.switchyard_capacity(self.call)
            sy.switchyard_capacity(self.call)
            zero = sy.switchyard_history(self.call)["totals"]
            self.assertEqual(zero["gpu_samples"], 1)
            self.assertEqual(
                (zero["mean_gpu_percent"], zero["max_gpu_percent"]), (0, 0)
            )
            sy.switchyard_capacity(self.call)
            sy.shared_workloads(self.call, {})
            clock.return_value += 900
            sy.shared_workloads(self.call, {})
            clock.return_value += 900
            sy.shared_workloads(self.call, {})
            history = sy.switchyard_history(self.call, 1)
        self.assertEqual(
            [
                (
                    r["reads"],
                    r["gpu_samples"],
                    r["mean_gpu_percent"],
                    r["max_gpu_percent"],
                )
                for r in [history["totals"], *history["buckets"]]
            ],
            [(6, 4, 35, 90), (4, 3, 40, 90), (1, 1, 20, 20), (1, 0, None, None)],
        )
        self.assertNotIn("gpu_percent", history["totals"])

    def test_gpu_store_reopens_with_exact_added_columns(self):
        self.data.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(SCHEMA_051)
            db.execute(
                "ALTER TABLE observations ADD COLUMN gpu_samples INTEGER NOT NULL DEFAULT 0"
            )
            db.execute(
                "ALTER TABLE observations ADD COLUMN gpu_total REAL NOT NULL DEFAULT 0"
            )
            db.execute("ALTER TABLE observations ADD COLUMN gpu_peak REAL")
            sql = db.execute("SELECT sql FROM sqlite_schema").fetchone()[0]
        before = self.db.read_bytes()
        result = sy.switchyard_history(self.call)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(result["status"], "empty", sql)
        self.assertIsNone(result["totals"]["max_gpu_percent"])
        sy.switchyard_overview(self.call)
        self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 1)

    def seed_051(self):
        self.data.mkdir(parents=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(SCHEMA_051)
            db.executemany(
                """INSERT INTO observations VALUES (
                    ?, 'dashboard', ?, ?, 4, 105.5, 45.5, 1, 1,
                    2, 3, 90, 20, 2, 3, 2, 70.0, 50.0, 4, 400, 3, 300
                )""",
                [
                    (1797408000, 1797408059, 1797408061),  # Straddles the cutoff.
                    (1800000000, 1800000000, 1800000030),
                ],
            )
            rows = db.execute("SELECT * FROM observations ORDER BY slot DESC")
            return rows.fetchone()

    def test_051_query_upgrades_retained_values_without_fabricating_gpu_samples(self):
        retained = self.seed_051()
        with patch.object(time, "time", return_value=1800000060):
            history = sy.switchyard_history(self.call, 720)
            self.assertEqual(history["status"], "ok")
            totals = history["totals"]
            self.assertEqual((totals["dashboard_reads"], totals["tool_reads"]), (4, 0))
            self.assertEqual(totals["mean_cpu_percent"], 35)
            self.assertEqual(totals["gpu_samples"], 0)
            self.assertIsNone(totals["mean_gpu_percent"])
            self.assertIsNone(totals["max_gpu_percent"])
            with closing(sqlite3.connect(self.db)) as db:
                rows = db.execute("SELECT * FROM observations").fetchall()
                self.assertEqual(rows, [retained + (0, 0, None)])
        self.assertEqual(self.restart_query(1800000060), history)

    def test_051_upgrade_prune_and_first_write_roll_back_together(self):
        self.seed_051()
        before = self.db.read_bytes()
        connect = sqlite3.connect
        denied = []

        def authorize(action, table, *_):
            if action == sqlite3.SQLITE_INSERT and table == "observations":
                denied.append(table)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        def block_insert(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(authorize)
            return db

        with (
            patch.object(time, "time", return_value=1800000060),
            patch.object(queue_windows, "resources", return_value={"gpu_percent": 20}),
        ):
            with patch.object(sqlite3, "connect", block_insert):
                live = sy.shared_workloads(self.call, {})
            self.assertEqual(live["gpu_percent"], 20)
            self.assertEqual(denied, ["observations"])
            self.assertEqual(self.db.read_bytes(), before)
            self.assertEqual(self.stored(), (2, 1797408059))
            sy.shared_workloads(self.call, {})
            self.assertEqual(self.stored(), (1, 1800000000))
        totals = self.restart_query(1800000060)["totals"]
        self.assertEqual((totals["dashboard_reads"], totals["gpu_samples"]), (5, 1))
        self.assertEqual(
            (totals["mean_gpu_percent"], totals["max_gpu_percent"]), (20, 20)
        )
        self.assertEqual(self.restart_query(1802592001)["status"], "empty")
        self.assertEqual(self.stored(), (0, None))

    def test_partial_or_foreign_schema_is_not_an_upgrade_candidate(self):
        statements = (
            "ALTER TABLE observations ADD COLUMN gpu_samples INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE observations ADD COLUMN gpu_peak REAL",
            "CREATE INDEX unexpected ON observations(reads)",
        )
        for index, statement in enumerate(statements):
            with self.subTest(statement=statement):
                self.data = self.root / f"foreign-{index}"
                self.db = self.data / "history.sqlite3"
                self.call = local_call(self.data)
                self.seed_051()
                with closing(sqlite3.connect(self.db)) as db:
                    db.execute(statement)
                before = self.db.read_bytes()
                self.assert_unavailable()
                self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
                self.assertEqual(self.db.read_bytes(), before)

    def test_busy_database_drops_write_without_stalling_or_poisoning_retry(self):
        sy.switchyard_overview(self.call)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
            self.assert_unavailable()
            self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 1)
        sy.switchyard_workloads(self.call)
        self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 2)

    def assert_unavailable(self):
        self.assertEqual(
            sy.switchyard_history(self.call),
            {"status": "unavailable", "error": "Observation history unavailable."},
        )

    def test_foreign_files_links_and_sidecars_are_untouched(self):
        self.data.mkdir(parents=True)
        target = self.root / "PRIVATE-file"
        target.write_bytes(b"PRIVATE-data")
        self.db.hardlink_to(target)
        self.assert_unavailable()
        self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
        self.assertEqual(target.read_bytes(), b"PRIVATE-data")
        self.db.unlink()
        with closing(sqlite3.connect(self.db)) as foreign:
            foreign.execute("CREATE TABLE other (private TEXT)")
        contents = self.db.read_bytes()
        self.assert_unavailable()
        sy.switchyard_overview(self.call)
        self.assertEqual(self.db.read_bytes(), contents)
        self.db.write_bytes(b"PRIVATE-not-sqlite")
        self.assert_unavailable()
        sy.switchyard_overview(self.call)
        self.assertEqual(self.db.read_bytes(), b"PRIVATE-not-sqlite")
        self.db.unlink()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(self.db) + suffix)
            sidecar.write_bytes(b"PRIVATE-contents")
            self.assert_unavailable()
            self.assertEqual(sidecar.read_bytes(), b"PRIVATE-contents")
            sidecar.unlink()
        self.assertEqual(sy.switchyard_history(self.call)["status"], "empty")
        link = self.root / "redirect"
        _winapi.CreateJunction(str(self.data), str(link))
        self.call.services.data_dir = link / "absent"
        self.assert_unavailable()
        self.assertFalse((self.data / "absent").exists())

    def test_store_reopens_across_sqlite_page_sizes_but_not_untrusted_operations(self):
        sy.switchyard_overview(self.call)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("PRAGMA page_size=8192")
            db.execute("VACUUM")
        sy.switchyard_overview(self.call)
        self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 2)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("PRAGMA ignore_check_constraints=ON")
            db.execute("UPDATE observations SET operation='PRIVATE-text'")
        self.assert_unavailable()

    def test_policy_denials_and_settings_failure_keep_reads_available(self):
        sy.switchyard_overview(self.call)
        before = self.db.read_bytes()

        def fail(*args):
            raise RuntimeError("PRIVATE-reason")

        for method in ("check_read", "check_write"):
            for denied in (self.data, self.db):
                with patch.object(
                    self.call.services.policy, method, lambda path: path == denied
                ):
                    self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
                    self.assert_unavailable()
                    self.assertEqual(self.db.read_bytes(), before)
        for key, broken in (
            ("settings", SimpleNamespace(get=fail)),
            ("policy", SimpleNamespace(check_read=lambda path: None, check_write=fail)),
        ):
            with patch.object(self.call.services, key, broken):
                self.assertEqual(sy.switchyard_overview(self.call)["busy"], 0)
                self.assert_unavailable()
                self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(sy.switchyard_history(self.call)["totals"]["reads"], 1)

    def workloads_child(self, pool, number):
        child = self.enterContext(
            subprocess.Popen(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    "import json, sys, switchyard as sy; "
                    "from tests.test_history import local_call; "
                    "call = local_call(sys.argv[1]); "
                    "call.session_id = sys.argv[2]; "
                    "print('ready', flush=True); "
                    "count = int(input()); "
                    "print(json.dumps([sy.switchyard_workloads(call) for _ in range(count)]))",
                    str(self.data),
                    f"PRIVATE-child-{number}",
                ],
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
        )
        self.addCleanup(child.kill)
        # Finish interpreter startup before synchronizing the actual reads.
        ready = pool.submit(child.stdout.readline)
        self.assertEqual(ready.result(timeout=20), "ready\n")
        return child

    def check_workloads(self, child, count):
        output, _ = child.communicate(f"{count}\n", timeout=20)
        self.assertEqual(child.returncode, 0)
        replies = json.loads(output)
        self.assertEqual(len(replies), count)
        for reply in replies:
            self.assertEqual((reply["health"], reply["busy"]), ("ok", 0))
            self.assertEqual(reply["rows"], [])

    def test_concurrent_readers_keep_live_replies_when_history_is_busy(self):
        sy.switchyard_overview(self.call)
        before = sy.switchyard_history(self.call)
        self.assertEqual(before["totals"]["reads"], 1)
        start = Barrier(6, timeout=20)

        def session(number):
            call = local_call(self.data)
            call.session_id = f"PRIVATE-{number}"
            start.wait()
            reply = sy.switchyard_overview(call)
            self.assertEqual((reply["health"], reply["busy"]), ("ok", 0))

        def process(child):
            start.wait()
            self.check_workloads(child, 1)

        # Keep a real writer active until all six live reads have returned.
        pool = self.enterContext(ThreadPoolExecutor(max_workers=6))
        children = [self.workloads_child(pool, n) for n in range(2)]
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("BEGIN IMMEDIATE")
            futures = [pool.submit(process, child) for child in children]
            futures.extend(pool.submit(session, n) for n in range(4))
            for future in futures:
                future.result(timeout=25)
        after = sy.switchyard_history(self.call)
        self.assertEqual(after["operations"], before["operations"])
        self.assertEqual(after["totals"], before["totals"])
        self.assertEqual(sy.switchyard_workloads(self.call)["busy"], 0)
        recovered = sy.switchyard_history(self.call)
        self.assertEqual(recovered["operations"]["overview"]["reads"], 1)
        self.assertEqual(recovered["operations"]["workloads"]["reads"], 1)
        self.assertEqual(recovered["totals"]["reads"], 2)

    def test_concurrent_sessions_and_processes_share_a_bounded_store(self):
        sessions = [local_call(self.data) for _ in range(4)]
        for number, call in enumerate(sessions):
            call.session_id = f"PRIVATE-{number}"
        # Exact retention requires uncontended writes. Alternate session rounds
        # with independent processes, waiting for each writer before the next.
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))
        for number in range(2):
            child = self.workloads_child(pool, number)
            for _ in range(5):
                for call in sessions:
                    future = pool.submit(sy.switchyard_overview, call)
                    self.assertEqual(future.result(timeout=20)["busy"], 0)
            self.check_workloads(child, 10)
        history = sy.switchyard_history(self.call)
        self.assertEqual(history["operations"]["overview"]["reads"], 40)
        self.assertEqual(history["operations"]["workloads"]["reads"], 20)
        self.assertEqual(history["totals"]["reads"], 60)
        self.assertLessEqual(self.stored()[0], 4)
