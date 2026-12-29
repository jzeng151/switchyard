"""Read predictions through the registered tool function on private measurements."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import switchyard as sy
from switchyard import direct, runner


class Prediction(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.home / "plugin-data/switchyard"
        self.policy = SimpleNamespace(check_read=lambda path: None)
        self.session = SimpleNamespace(
            platform="local",
            surface="desktop",
            session_id="chat",
            origin=None,
            cron=None,
        )
        self.call = SimpleNamespace(
            session_id="chat",
            interrupted=False,
            session=self.session,
            services=SimpleNamespace(
                policy=self.policy,
                data_dir=self.data,
                host_settings={"terminal.backend": "local"},
            ),
        )
        self.end = time.time() - 60

    def predict(self, source="terminal", kind="test"):
        return sy.switchyard_predict(self.call, source, kind)

    def record(
        self,
        seconds,
        cpu,
        peak,
        processes=2,
        source="terminal",
        kind="test",
        state="succeeded",
    ):
        self.end += 1
        writer = direct.begin(self.data, source, kind)
        writer.finish(
            state,
            dict(
                started_at_unix_s=self.end - seconds,
                finished_at_unix_s=self.end,
                elapsed_seconds=seconds,
                cpu_seconds=cpu,
                peak_commit_bytes=peak,
                total_processes=processes,
            ),
        )

    def three(self):
        direct.set_enabled(self.data, True)
        self.record(2, 1, 20)
        self.record(1, 4, 30)
        self.record(20, 20, 10)

    def test_paired_cpu_rates_not_ratio_of_medians(self):
        self.assertEqual(self.predict(), {"status": "disabled"})
        self.assertFalse(self.data.exists())
        self.three()
        result = self.predict()
        self.assertEqual(result["status"], "estimated")
        self.assertEqual(result["samples"], 3)
        self.assertEqual(
            result["ranges"]["average_cores"], {"min": 0.5, "median": 1, "max": 4}
        )
        self.assertEqual(result["ranges"]["peak_commit_bytes"]["median"], 20)
        self.assertEqual(result["ranges"]["total_processes"]["max"], 2)
        self.record(3, 0, 0, 1)
        result = self.predict()
        self.assertEqual(
            result["ranges"]["average_cores"], {"min": 0, "median": 0.75, "max": 4}
        )
        self.assertEqual(result["ranges"]["elapsed_seconds"]["median"], 2.5)
        self.assertEqual(result["ranges"]["cpu_seconds"]["median"], 2.5)
        self.assertEqual(result["ranges"]["peak_commit_bytes"]["min"], 0)

    def test_threshold_and_typed_selection(self):
        direct.set_enabled(self.data, True)
        for source, kind in [
            ("terminal", "vitest"),
            ("switchyard", "test"),
            ("Private project", "test"),
            ("terminal", ""),
            ("terminal", None),
            (None, None),
        ]:
            self.assertIn("error", self.predict(source, kind))
        for kind in runner.RECIPES:
            self.record(3, 1, 45, source="switchyard", kind=kind)
            self.assertEqual(self.predict("switchyard", kind)["samples"], 1)
        for kind in direct.TERMINAL_KINDS:
            self.assertEqual(self.predict("terminal", kind)["samples"], 0)
            self.record(1, 1, 10, kind=kind)
            self.record(2, 2, 20, kind=kind)
            result = self.predict("terminal", kind)
            self.assertEqual(result["status"], "insufficient_history")
            self.assertEqual(result["samples"], 2)
            self.assertFalse(any(result["ranges"].values()))

    def test_missing_measurements_do_not_turn_into_a_low_estimate(self):
        self.three()
        self.record(5, None, None, None)
        result = self.predict()
        self.assertEqual(result["status"], "partial")
        for metric in (
            "cpu_seconds",
            "peak_commit_bytes",
            "average_cores",
            "total_processes",
        ):
            self.assertIsNone(result["ranges"][metric])
            self.assertEqual(result["coverage"][metric], 3)
        self.assertEqual(result["coverage"]["elapsed_seconds"], 4)
        self.assertEqual(result["ranges"]["elapsed_seconds"]["median"], 3.5)

    def test_incomplete_scan_suppresses_numbers_until_restored(self):
        self.three()
        self.record(55, 49, 1200)
        slowest = next(
            p
            for p in self.data.rglob("row.json")
            if json.loads(p.read_bytes())[2]["elapsed_seconds"] == 55
        )
        self.policy.check_read = lambda p: p == slowest
        result = self.predict()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["samples"], 3)
        self.assertFalse(any(result["ranges"].values()))
        self.policy.check_read = lambda p: None
        self.assertEqual(self.predict()["ranges"]["elapsed_seconds"]["max"], 55)

    def test_ignored_outcomes_and_invalid_interval(self):
        self.three()
        for state in ("cancelled", "timed_out", "failed", "cleanup_unverified"):
            self.record(30, 30, 50, state=state)
        writer = direct.begin(self.data, "terminal", "test")
        try:
            self.assertEqual(self.predict()["excluded"]["running"], 1)
        finally:
            writer.close()
        result = self.predict()
        self.assertEqual(result["samples"], 3)
        self.assertEqual(
            result["excluded"],
            dict(abandoned=1, failed=1, timed_out=1, cancelled=1, cleanup_unverified=1),
        )
        self.record(0, 0, 2)
        result = self.predict()
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse(any(result["ranges"].values()))

    def test_time_window_and_unrepresentable_duration(self):
        from unittest.mock import patch

        self.three()
        end = self.end
        with patch("time.time", return_value=end - 2 + 30 * 86400):
            self.assertEqual(self.predict()["status"], "estimated")
        with patch("time.time", return_value=end - 1.9 + 30 * 86400):
            self.assertEqual(self.predict()["samples"], 2)
        with patch("time.time", return_value=end - 0.1):
            self.assertEqual(self.predict()["status"], "incomplete")
        self.record(1e-308, 1, 100)
        self.assertEqual(self.predict()["status"], "incomplete")

    def test_prediction_does_not_cross_sessions_or_revocation(self):
        self.three()
        for platform in ("telegram", "discord", ""):
            self.session.platform = platform
            self.assertEqual(self.predict(), {"status": "unavailable"})
        self.session.platform = "local"

        def revoked(path):
            if path.name == "row.json":
                self.session.origin = object()

        self.policy.check_read = revoked
        self.assertNotIn("ranges", self.predict())
        self.session.origin = None
        self.policy.check_read = lambda p: None
        self.assertEqual(self.predict()["status"], "estimated")
        direct.set_enabled(self.data, False)
        self.assertEqual(self.predict(), {"status": "disabled"})
        direct.set_enabled(self.data, True)
        self.assertEqual(self.predict()["samples"], 0)

    def test_cli_read_only_matches_the_tool(self):
        track = Path(direct.__file__).with_name("track.py")

        def invoke(*args):
            return subprocess.run(
                [sys.executable, "-I", "-B", track, "predict", *args],
                capture_output=True,
                timeout=8,
                env=dict(os.environ, HERMES_HOME=str(self.home)),
                cwd=self.home,
            )

        self.assertEqual(invoke("--kind", "test", "--", "bad.exe").returncode, 2)
        self.assertEqual(
            json.loads(invoke("--kind", "test").stdout), {"status": "disabled"}
        )
        self.three()

        def records():
            return {
                p: (p.stat().st_mtime_ns, p.read_bytes())
                for p in self.data.rglob("*")
                if p.is_file()
            }

        before = records()
        result = invoke("--kind", "test")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), self.predict())
        self.assertEqual(before, records())
