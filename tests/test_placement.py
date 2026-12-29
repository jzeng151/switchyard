"""Placement is a resource observation, not an admission decision."""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import switchyard as sy
from switchyard import queue_windows as windows

GIB = 1024**3


class Placement(unittest.TestCase):
    def setUp(self):
        # TEMP can contain a native 8.3 alias. Select the direct test worktree.
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(
            strict=True
        )
        (self.root / "tests").mkdir()
        self.data = self.root / "private-data"
        self.data.mkdir()
        self.peer = self.data / "cachymain.json"
        self.settings = {"project": str(self.root)}
        self.services = SimpleNamespace(
            host_settings={"terminal.backend": "local"},
            settings=self.settings,
            policy=SimpleNamespace(
                check_read=lambda _: None, check_write=lambda _: None
            ),
            data_dir=self.data,
        )
        self.call = SimpleNamespace(
            session_id="private-chat", interrupted=False, services=self.services
        )
        self.local = dict(
            cpu_percent=10.0,
            available_ram_bytes=6 * GIB,
            available_commit_bytes=5 * GIB,
        )
        self.sample = dict(
            version=1,
            sampled_at_unix_s=int(time.time()),
            logical_cpus=12,
            cpu_percent=25,
            available_ram_bytes=4 * GIB,
            heavy_busy=False,
        )

    def advice(self, **changes):
        with patch.object(windows, "headroom", return_value={**self.local, **changes}):
            result = sy.switchyard_placement(self.call)
        self.assertNotIn("private", str(result))
        self.assertNotIn(self.root.name, str(result))
        self.assertNotIn("token", str(result))
        self.assertIn("advisory", result)
        return result

    def test_local_headroom_needs_no_queue_or_history_or_peer(self):
        with (
            patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.root / "absent")),
            patch("switchyard.timing_evidence.collect") as collect,
            patch("switchyard.observer.snapshot") as scan,
        ):
            report = self.advice(
                cpu_percent=79.9,
                available_ram_bytes=4 * GIB,
                available_commit_bytes=4 * GIB,
            )
            self.assertEqual(report["recommendation"], "windows")
            self.assertEqual(report["cachymain"], {"status": "unavailable"})
            self.assertEqual(report["windows_timing"], {"status": "disabled"})
            self.assertEqual(report["recipe"], "unittest")
            self.assertIsNone(report["project"])
            collect.assert_not_called()
            scan.assert_not_called()
            self.assertFalse(list(self.data.iterdir()))

    def test_pressure_requires_wait_or_confirmed_peer_headroom(self):
        for changes in [
            dict(cpu_percent=80),
            dict(available_ram_bytes=4 * GIB - 1),
            dict(available_commit_bytes=0),
        ]:
            with self.subTest(**changes):
                self.assertEqual(self.advice(**changes)["recommendation"], "wait")
                self.peer.write_text(json.dumps(self.sample))
                answer = self.advice(**changes)
                self.assertEqual(answer["recommendation"], "consider_cachymain")
                self.assertIn("compatibility", answer["reason"])
                self.assertEqual(self.advice()["recommendation"], "windows")
                self.peer.unlink()

    def test_stale_busy_or_incomplete_peer_cannot_justify_a_move(self):
        with patch(
            "switchyard.peer.time.time",
            return_value=self.sample["sampled_at_unix_s"] + 60,
        ):
            for changes in [
                dict(heavy_busy=True),
                dict(heavy_busy=None),
                dict(cpu_percent=None),
                dict(cpu_percent=80),
                dict(available_ram_bytes=4 * GIB - 1),
                dict(sampled_at_unix_s=self.sample["sampled_at_unix_s"] - 1),
            ]:
                with self.subTest(**changes):
                    self.peer.write_text(json.dumps({**self.sample, **changes}))
                    self.assertEqual(
                        self.advice(cpu_percent=99)["recommendation"], "wait"
                    )
            self.peer.write_text(json.dumps(self.sample))
            self.assertEqual(
                self.advice(cpu_percent=99)["recommendation"], "consider_cachymain"
            )
            self.services.policy.check_read = lambda path: path == self.peer
            self.assertEqual(self.advice(cpu_percent=99)["recommendation"], "wait")

    def test_missing_windows_measurement_is_not_idle_or_a_reason_to_offload(self):
        self.peer.write_text(json.dumps(self.sample))
        for key in self.local:
            with self.subTest(key=key):
                self.assertEqual(
                    self.advice(**{key: None})["recommendation"], "unknown"
                )
        self.assertEqual(self.advice()["recommendation"], "windows")

    def test_no_advice_on_invalid_selection_or_inactive_session(self):
        with patch.object(windows, "headroom") as sample:
            self.assertIn("error", sy.switchyard_placement(self.call, "private"))
            self.call.interrupted = True
            self.assertIn("error", sy.switchyard_placement(self.call))
            self.call.interrupted = False
            self.services.host_settings["terminal.backend"] = "ssh"
            self.assertIn("error", sy.switchyard_placement(self.call))
            sample.assert_not_called()

    def test_selection_or_session_change_discards_advice_and_times(self):
        self.settings["history_enabled"] = True
        for target, field, value in [
            (self.call, "session_id", "private-other"),
            (self.call, "interrupted", True),
            (self.services, "data_dir", self.root / "other"),
            (self.services, "settings", {**self.settings, "timeout_seconds": 5}),
            (self.services, "settings", {**self.settings, "history_enabled": False}),
        ]:
            old = getattr(target, field)

            def change():
                setattr(target, field, value)
                return self.local

            with (
                self.subTest(field=field),
                patch.object(windows, "headroom", side_effect=change),
            ):
                try:
                    self.assertEqual(set(sy.switchyard_placement(self.call)), {"error"})
                finally:
                    setattr(target, field, old)
        self.assertEqual(
            self.advice()["windows_timing"]["status"], "insufficient_history"
        )

    def test_slow_validation_expires_measurements_at_decision_time(self):
        from switchyard import placement

        sample = dict(self.sample, status="fresh", age_seconds=60)
        clock = SimpleNamespace(
            monotonic=lambda: 15, time=lambda: sample["sampled_at_unix_s"] + 61
        )
        with patch.object(placement, "time", clock):
            pressure = dict(self.local, cpu_percent=99)
            result = placement.advise(pressure, sample, 10)
            self.assertEqual(result["recommendation"], "wait")
            self.assertEqual(
                result["cachymain"], {"status": "stale", "age_seconds": 61}
            )
            expired = placement.advise(self.local, sample, 9.9)
            self.assertEqual(expired["recommendation"], "unknown")
            self.assertEqual(expired["windows"], dict.fromkeys(self.local))

    def test_registry_withdrawal_during_peer_read_requires_a_new_check(self):
        projects = [dict(name="demo", path=str(self.root), recipes=["unittest"])]
        self.settings["projects"] = projects

        def withdraw(services):
            services.settings["projects"] = []
            return {"status": "unavailable"}

        with patch.object(windows, "headroom", return_value=self.local):
            with patch("switchyard.peer.snapshot", withdraw):
                self.assertEqual(
                    set(sy.switchyard_placement(self.call, "demo", "unittest")),
                    {"error"},
                )
            self.settings["projects"] = projects
            result = sy.switchyard_placement(self.call, "demo", "unittest")
            self.assertEqual(
                (result["project"], result["recommendation"]), ("demo", "windows")
            )

    def test_native_pair_does_not_consume_the_observer_baseline(self):
        prior = windows._previous
        with patch.object(
            windows, "_cpu_point", side_effect=[(1.0, 100, 200), (1.15, 150, 400)]
        ):
            self.assertEqual(windows.headroom()["cpu_percent"], 75.0)
        self.assertIs(windows._previous, prior)
        with (
            patch.object(windows, "_system", return_value=False),
            patch.object(windows, "_memory", return_value=False),
        ):
            self.assertEqual(windows.headroom(), dict.fromkeys(self.local))

    def test_invalid_or_delayed_counter_deltas_do_not_show_headroom(self):
        for second in [
            (1.01, 150, 400),
            (15, 150, 400),
            (1.15, 99, 400),
            (1.15, 200, 200),
            (1.15, 301, 400),
            None,
        ]:
            with (
                self.subTest(second=second),
                patch.object(
                    windows, "_cpu_point", side_effect=[(1.0, 100, 200), second]
                ),
            ):
                self.assertIsNone(windows.headroom()["cpu_percent"])
