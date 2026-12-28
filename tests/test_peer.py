"""Exercise the operator input boundary and the session-visible comparison."""

import _winapi
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import switchyard as sy
from switchyard import queue_windows


class Comparison(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data = self.home / "plugin-data/switchyard"
        self.data.mkdir(parents=True)
        self.path = self.data / "cachymain.json"
        self.queue = self.home / "queue"
        self.queue.mkdir()
        self.enterContext(patch.dict(os.environ, HEAVY_QUEUE_DIR=str(self.queue)))
        self.services = SimpleNamespace(
            host_settings={"terminal.backend": "local"},
            settings={},
            policy=SimpleNamespace(
                check_read=lambda path: None, check_write=lambda path: None
            ),
            data_dir=self.data,
        )
        self.call = SimpleNamespace(
            session_id="private-chat", interrupted=False, services=self.services
        )
        self.sample = dict(
            version=1,
            sampled_at_unix_s=int(time.time()),
            available_ram_bytes=42_000_000_000,
            logical_cpus=12,
            cpu_percent=0.0,
            heavy_busy=False,
        )

    def publish(self, raw):
        return subprocess.run(
            [sys.executable, "-B", "-m", "capacity.import_windows"],
            input=raw,
            env=dict(os.environ, HERMES_HOME=str(self.home)),
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            timeout=20,
        )

    def compare(self):
        reply = sy.switchyard_compare(self.call)
        self.assertEqual(set(reply), {"windows", "cachymain", "advisory"})
        self.assertNotIn("token", reply["windows"])
        self.assertNotIn("rows", reply["windows"])
        self.assertNotIn("private", str(reply))
        self.assertNotIn(self.home.name, str(reply))
        return reply["cachymain"]

    def test_import_is_explicit_atomic_and_rejects_bad_updates(self):
        first = self.publish(json.dumps(self.sample).encode())
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(self.compare()["status"], "fresh")
        before = self.path.read_bytes()
        for extra in ({"private": "private"}, {"sampled_at_unix_s": 10}):
            failed = self.publish(json.dumps({**self.sample, **extra}).encode())
            self.assertNotEqual(failed.returncode, 0)
            self.assertNotIn(b"private", failed.stderr + failed.stdout)
            self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.data.iterdir()), [self.path])
        updated = self.publish(json.dumps(dict(self.sample, heavy_busy=True)).encode())
        self.assertEqual(updated.returncode, 0, updated.stderr)
        self.assertIs(self.compare()["heavy_busy"], True)

    def test_delayed_idle_import_does_not_replace_newer_busy_sample(self):
        busy = dict(self.sample, heavy_busy=True, cpu_percent=99.9)
        self.assertEqual(self.publish(json.dumps(busy).encode()).returncode, 0)
        saved = self.path.read_bytes()
        earlier = dict(self.sample, sampled_at_unix_s=busy["sampled_at_unix_s"] - 40)
        late = self.publish(json.dumps(earlier).encode())
        self.assertNotEqual(late.returncode, 0)
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertIs(self.compare()["heavy_busy"], True)
        self.path.write_bytes(b"{broken")
        self.assertEqual(self.publish(json.dumps(earlier).encode()).returncode, 0)
        self.assertIs(self.compare()["heavy_busy"], False)

    def test_zero_available_memory_is_a_reading_not_missing_data(self):
        earlier = dict(self.sample, sampled_at_unix_s=int(time.time()) - 10)
        self.assertEqual(self.publish(json.dumps(earlier).encode()).returncode, 0)
        zero = dict(self.sample, available_ram_bytes=0, heavy_busy=True)
        self.assertEqual(self.publish(json.dumps(zero).encode()).returncode, 0)
        current = self.compare()
        self.assertIs(current["heavy_busy"], True)
        self.assertEqual(current["available_ram_bytes"], 0)
        self.path.write_text(json.dumps(dict(zero, available_ram_bytes=False)))
        self.assertEqual(self.compare(), {"status": "unavailable"})

    def test_import_refuses_redirected_target_and_keeps_previous_sample(self):
        raw = json.dumps(self.sample).encode()
        self.path.write_bytes(raw)
        newer = json.dumps(dict(self.sample, heavy_busy=True)).encode()
        outside = self.home / "private"
        outside.hardlink_to(self.path)
        self.assertNotEqual(self.publish(newer).returncode, 0)
        self.assertEqual(outside.read_bytes(), raw)
        outside.unlink()
        self.data.rename(outside)
        _winapi.CreateJunction(str(outside), str(self.data))
        self.assertNotEqual(self.publish(newer).returncode, 0)
        self.assertEqual((outside / self.path.name).read_bytes(), raw)

    def test_opted_in_comparison_counts_one_local_read_without_peer_data(self):
        self.services.settings["history_enabled"] = True
        self.path.write_text(json.dumps(self.sample))
        local = {
            "cpu_percent": None,
            "gpu_percent": None,
            "available_ram_bytes": 2500,
            "available_commit_bytes": 999,
        }
        with patch.object(queue_windows, "resources", return_value=local):
            self.assertEqual(self.compare()["status"], "fresh")
        report = sy.switchyard_history(self.call)
        self.assertEqual(report["totals"]["reads"], 1)
        self.assertEqual(report["totals"]["min_available_ram_bytes"], 2500)
        self.assertEqual(report["totals"]["cpu_samples"], 0)
        self.assertEqual(report["operations"]["capacity"]["reads"], 1)
        self.assertNotIn("cachymain", str(report))

    def test_no_file_no_peer_and_no_creation(self):
        self.data.rmdir()
        self.assertEqual(self.compare(), {"status": "unavailable"})
        self.assertFalse(self.data.exists())
        for change in ({"session_id": ""}, {"interrupted": True}):
            with patch.multiple(self.call, **change):
                self.assertIn("error", sy.switchyard_compare(self.call))

    def test_age_boundary_clock_skew_and_missing_measurements(self):
        self.path.write_text(
            json.dumps(dict(self.sample, heavy_busy=None, cpu_percent=None))
        )
        stamp = self.sample["sampled_at_unix_s"]
        with patch("time.time", return_value=stamp + 60):
            peer = self.compare()
            self.assertEqual(peer["status"], "fresh")
            self.assertIsNone(peer["heavy_busy"])
            self.assertIsNone(peer["cpu_percent"])
        with patch("time.time", return_value=stamp + 61):
            self.assertEqual(self.compare(), {"status": "stale", "age_seconds": 61})
        with patch("time.time", return_value=stamp - 1):
            self.assertEqual(self.compare(), {"status": "unavailable"})
        self.assertEqual(self.compare()["status"], "fresh")

    def test_bad_data_discloses_nothing_then_recovers(self):
        raw = json.dumps(self.sample).encode()
        bad = [b"", b"\xff", b"[]", b"{" + b'"version":1,' + raw[1:], raw + b" " * 1024]
        for name, value in (
            ("version", True),
            ("version", 2),
            ("logical_cpus", 0),
            ("available_ram_bytes", -1),
            ("available_ram_bytes", 5.5),
            ("cpu_percent", float("nan")),
            ("cpu_percent", 101),
            ("cpu_percent", False),
            ("heavy_busy", 1),
            ("hostname", "private"),
        ):
            bad.append(json.dumps({**self.sample, name: value}).encode())
        for body in bad:
            self.path.write_bytes(body)
            self.assertEqual(self.compare(), {"status": "unavailable"})
        self.path.write_bytes(raw)
        self.queue.rmdir()
        reply = sy.switchyard_compare(self.call)
        self.assertEqual(reply["windows"]["health"], "unknown")
        self.assertIsNone(reply["windows"]["free"])
        self.assertIs(reply["cachymain"]["heavy_busy"], False)
        self.assertEqual(reply["cachymain"]["cpu_percent"], 0)

    def test_denied_or_redirected_input_not_opened(self):
        self.path.write_text(json.dumps(self.sample))
        for denied in (self.data, self.path):
            with (
                patch.object(self.services.policy, "check_read", lambda p: p == denied),
                patch.object(queue_windows, "read") as reader,
            ):
                self.assertEqual(self.compare(), {"status": "unavailable"})
                reader.assert_not_called()
        extra = self.home / "private"
        extra.hardlink_to(self.path)
        with patch.object(queue_windows, "read") as reader:
            self.assertEqual(self.compare(), {"status": "unavailable"})
            reader.assert_not_called()
        extra.unlink()
        redirected = self.home / "alias"
        _winapi.CreateJunction(str(self.data), str(redirected))
        with (
            patch.object(self.services, "data_dir", redirected),
            patch.object(queue_windows, "read") as reader,
        ):
            self.assertEqual(self.compare(), {"status": "unavailable"})
            reader.assert_not_called()
        self.assertEqual(self.compare()["status"], "fresh")
