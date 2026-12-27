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
from types import SimpleNamespace
from unittest.mock import patch

import switchyard as sy
from switchyard import queue_windows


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

    def test_concurrent_sessions_and_processes_share_a_bounded_store(self):
        def session(number):
            call = local_call(self.data)
            call.session_id = f"PRIVATE-{number}"
            for _ in range(10):
                self.assertEqual(sy.switchyard_overview(call)["busy"], 0)

        def process():
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-c",
                    "import sys, switchyard as sy; "
                    "from tests.test_history import local_call; "
                    "call = local_call(sys.argv[1]); "
                    "assert all(sy.switchyard_workloads(call)['busy'] == 0 for _ in range(10))",
                    str(self.data),
                ],
                cwd=Path(__file__).resolve().parents[1],
                timeout=20,
                check=True,
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(session, n) for n in range(4)]
            futures.extend(pool.submit(process) for _ in range(2))
            for future in futures:
                future.result(timeout=25)
        history = sy.switchyard_history(self.call)
        self.assertEqual(history["operations"]["overview"]["reads"], 40)
        self.assertEqual(history["operations"]["workloads"]["reads"], 20)
        self.assertEqual(history["totals"]["reads"], 60)
        self.assertLessEqual(self.stored()[0], 4)
