"""The direct store's public contract on disposable Windows profiles."""

import _winapi
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from switchyard import direct, queue_windows as windows


class Store(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(
            strict=True
        )
        self.data = self.home / "plugin-data" / "switchyard"
        self.policy = SimpleNamespace(check_read=lambda path: None)

    def view(self, **kwargs):
        return direct.observe(self.data, self.policy, **kwargs)

    def files(self):
        # A running lease locks byte zero even though the file is empty.
        return {
            p: p.read_bytes() if p.stat().st_size else b""
            for p in self.home.rglob("*")
            if p.is_file()
        }

    def test_only_an_operator_can_start_a_new_series(self):
        disabled = dict(status="disabled", limited=False, rows=[])
        self.assertFalse(direct.active(self.data))
        self.assertIsNone(direct.generation(self.data))
        self.assertEqual(self.view(), disabled)
        self.assertIsNone(direct.begin(self.data, "terminal", "test"))
        direct.set_enabled(self.data, False)
        self.assertEqual(list(self.home.iterdir()), [])

        direct.set_enabled(self.data, True)
        self.assertTrue(direct.active(self.data))
        files = self.files()
        self.assertTrue(files)
        direct.set_enabled(self.data, True)
        self.assertEqual(self.view(), dict(status="ok", limited=False, rows=[]))
        self.assertEqual(self.files(), files)
        direct.set_enabled(self.data, False)
        direct.set_enabled(self.data, False)
        self.assertEqual(self.view(), disabled)
        direct.set_enabled(self.data, True)
        self.assertNotEqual(self.files(), files)

    def test_grant_from_previous_series_never_joins_a_new_one(self):
        direct.set_enabled(self.data, True)
        before = direct.generation(self.data)
        self.assertTrue(before)
        direct.set_enabled(self.data, False)
        direct.set_enabled(self.data, True)
        self.assertNotEqual(direct.generation(self.data), before)
        files = self.files()
        self.assertIsNone(
            direct.begin(self.data, "switchyard", "unittest", expected=before)
        )
        self.assertEqual(self.files(), files)
        self.assertEqual(self.view(), dict(status="ok", limited=False, rows=[]))

    def start(self, source="terminal", kind="test", **kwargs):
        direct.set_enabled(self.data, True)
        writer = direct.begin(self.data, source, kind, **kwargs)
        self.assertIsNotNone(writer)
        self.addCleanup(writer.close)
        return writer

    def row(self):
        result = self.view()
        self.assertEqual(result["status"], "ok")
        self.assertFalse(result["limited"])
        (row,) = result["rows"]
        return row

    def test_one_row_from_real_launch_through_completion(self):
        direct.set_enabled(self.data, True)
        launch = time.time() - 3
        token = direct.generation(self.data)
        with patch("os.scandir", side_effect=AssertionError):
            writer = self.start("switchyard", "npm-test", expected=token)
        row = self.row()
        self.assertGreater(row["started_at_unix_s"], launch)
        metrics = dict(
            started_at_unix_s=row["started_at_unix_s"],
            finished_at_unix_s=None,
            elapsed_seconds=0,
            cpu_seconds=None,
            total_processes=None,
            peak_commit_bytes=None,
        )
        expected = dict(
            source="switchyard", kind="npm-test", state="running", **metrics
        )
        self.assertEqual(row, expected)

        metrics.update(
            started_at_unix_s=launch,
            elapsed_seconds=2.25,
            cpu_seconds=3.5,
            total_processes=2,
            peak_commit_bytes=16384,
        )
        with patch("os.scandir", side_effect=AssertionError):
            writer.sample(metrics)
        self.assertEqual(self.row(), expected | metrics)
        metrics.update(
            finished_at_unix_s=launch + 3, elapsed_seconds=3, cpu_seconds=None
        )
        writer.finish("succeeded", metrics)
        done = expected | metrics | dict(state="succeeded")
        self.assertEqual(self.row(), done)
        writer.finish("failed", metrics)
        writer.close()
        writer.sample({})
        self.assertEqual(self.row(), done)

    def test_close_without_result_and_new_series(self):
        writer = self.start()
        writer.close()
        writer.close()
        self.assertEqual(self.row()["state"], "abandoned")
        another = self.start(kind="render")
        self.assertCountEqual(
            [row["state"] for row in self.view()["rows"]], ["abandoned", "running"]
        )
        direct.set_enabled(self.data, False)
        self.assertEqual(self.view(), dict(status="disabled", limited=False, rows=[]))
        direct.set_enabled(self.data, True)
        before = self.files()
        another.sample(self.metrics())
        another.finish("cancelled", self.metrics(terminal=True))
        self.assertEqual(before, self.files())
        self.assertEqual(self.view(), dict(status="ok", limited=False, rows=[]))

    def metrics(self, *, terminal=False):
        now = time.time()
        return dict(
            started_at_unix_s=now - 1,
            finished_at_unix_s=now if terminal else None,
            elapsed_seconds=1,
            cpu_seconds=0.125,
            total_processes=1,
            peak_commit_bytes=4096,
        )

    def test_cleanup_unverified_without_native_end_time_or_counters(self):
        writer = self.start()
        metrics = dict(
            started_at_unix_s=time.time() - 1,
            elapsed_seconds=1,
            finished_at_unix_s=None,
        )
        writer.finish("cleanup_unverified", metrics)
        row = self.row()
        self.assertEqual(row["state"], "cleanup_unverified")
        for field in ("total_processes", "cpu_seconds", "peak_commit_bytes"):
            self.assertIsNone(row[field])

    def test_thirty_day_window_is_read_only_until_an_enabled_finish(self):
        epoch = time.time()
        day = 86400
        with patch("time.time", return_value=epoch):
            self.start().finish("failed", self.metrics(terminal=True))
            self.start(kind="build").close()
            ongoing = self.start(kind="install")
        with patch("time.time", return_value=epoch + 29 * day):
            self.assertEqual(len(self.view()["rows"]), 3)
            recent = self.start(kind="render")
            recent.finish("succeeded", self.metrics(terminal=True))
        before = self.files()
        with patch("time.time", return_value=epoch + 31 * day):
            view = self.view()
            self.assertFalse(view["limited"])
            self.assertCountEqual(
                [r["kind"] for r in view["rows"]], ["render", "install"]
            )
            self.assertEqual(self.files(), before)
            self.start(kind="browser").finish("failed", self.metrics(terminal=True))
            self.assertEqual(len(list(self.data.rglob("row.json"))), 3)
            ongoing.finish("succeeded", self.metrics(terminal=True))
            self.assertCountEqual(
                [r["state"] for r in self.view()["rows"]],
                ["failed", "succeeded", "succeeded"],
            )

    def test_expiry_survives_a_busy_owner_or_row(self):
        for locked in ("owner", "row.json"):
            with self.subTest(locked=locked):
                direct.set_enabled(self.data, False)
                now = time.time()
                self.start().finish("succeeded", self.metrics(terminal=True))
                token = direct.generation(self.data)
                series = self.data / "direct" / token
                (expired,) = series.iterdir()
                with patch("time.time", return_value=now + 31 * 86400):
                    with (expired / locked).open("rb"):
                        self.start().finish("failed", self.metrics(terminal=True))
                    self.start().finish("succeeded", self.metrics(terminal=True))
                    view = self.view()
                    self.assertFalse(view["limited"], view)
                    self.assertCountEqual(
                        [r["state"] for r in view["rows"]], ["failed", "succeeded"]
                    )
                    self.assertFalse(expired.exists())

    def test_expiry_after_reenable_does_not_delete_unrelated_or_malformed_data(self):
        now = time.time()
        self.start().finish("failed", self.metrics(terminal=True))
        (expired,) = self.data.rglob("row.json")
        other = expired.parent / "unrelated"
        other.write_bytes(b"keep")
        self.start(kind="render").close()
        malformed = next(p for p in self.data.rglob("row.json") if p != expired)
        malformed.write_bytes(b"not a row")
        direct.set_enabled(self.data, False)
        with patch("time.time", return_value=now + 31 * 86400):
            self.assertEqual(self.view()["status"], "disabled")
            self.assertTrue(expired.exists())
            self.start(kind="other").finish("succeeded", self.metrics(terminal=True))
            self.assertFalse(expired.exists())
            self.assertEqual(other.read_bytes(), b"keep")
            self.assertEqual(malformed.read_bytes(), b"not a row")
            self.assertEqual(self.row()["kind"], "other")

    def test_isolated_process_sees_live_lease_and_crashes_without_a_result(self):
        first = self.start(kind="browser")
        child = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import direct
data = Path(sys.argv[2])
policy = SimpleNamespace(check_read=lambda _: None)
w = direct.begin(data, 'switchyard', 'vitest')
view = direct.observe(data, policy)
if view['limited'] or sorted((r['kind'], r['state']) for r in view['rows']) != [('browser', 'running'), ('vitest', 'running')]:
    raise RuntimeError(view)
os._exit(19)
"""
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                child,
                Path(direct.__file__).parent,
                self.data,
            ],
            capture_output=True,
            timeout=15,
            cwd=self.home,
        )
        self.assertEqual(result.returncode, 19, result.stderr)
        view = self.view()
        self.assertCountEqual(
            [(r["kind"], r["state"]) for r in view["rows"]],
            [("browser", "running"), ("vitest", "abandoned")],
        )
        first.finish("timed_out", self.metrics(terminal=True))
        self.assertCountEqual(
            [r["state"] for r in self.view()["rows"]], ["timed_out", "abandoned"]
        )

    def test_failed_publications_release_the_lease_without_destroying_evidence(self):
        direct.set_enabled(self.data, True)
        before = self.files()
        with patch("os.rename", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                direct.begin(self.data, "terminal", "test")
        self.assertEqual(self.files(), before)
        self.assertFalse(self.view()["limited"])
        writer = self.start()
        initial = self.files()
        with patch("os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                writer.sample(self.metrics())
        self.assertEqual(self.files(), initial)
        metrics = self.metrics()
        writer.sample(metrics)
        with patch("os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                writer.finish("succeeded", self.metrics(terminal=True))
        writer.finish("failed", self.metrics(terminal=True))
        self.assertEqual(
            self.row(),
            dict(source="terminal", kind="test", state="abandoned", **metrics),
        )
        self.assertEqual(list(self.data.rglob("*.tmp")), [])
        self.start().finish("succeeded", self.metrics(terminal=True))
        self.assertCountEqual(
            [r["state"] for r in self.view()["rows"]], ["abandoned", "succeeded"]
        )

    def test_finish_between_read_and_lease_probe_is_not_abandonment(self):
        writer = self.start()
        probe = windows.lease_held

        def finish(path):
            writer.finish("cancelled", self.metrics(terminal=True))
            return probe(path)

        with patch.object(windows, "lease_held", finish):
            self.assertEqual(self.row()["state"], "cancelled")

    def test_junctions_and_traversal_never_create_or_read_target(self):
        target = self.home / "other"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(self.data.parent))
        for path in (
            self.data,
            target / ".." / "plugin-data" / "switchyard",
            Path("relative"),
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    direct.set_enabled(path, True)
                with self.assertRaises(ValueError):
                    direct.begin(path, "terminal", "test")
                self.assertEqual(
                    direct.observe(path, self.policy)["status"], "unavailable"
                )
        self.assertEqual(list(target.iterdir()), [])
        self.data.parent.rmdir()
        self.start().close()
        (path,) = self.data.rglob("row.json")
        moved = target / path.parent.name
        path.parent.rename(moved)
        _winapi.CreateJunction(str(moved), str(path.parent))
        with patch.object(windows, "lease_held", wraps=windows.lease_held) as probe:
            self.assertEqual(self.view(), dict(status="ok", limited=True, rows=[]))
            probe.assert_not_called()
        with patch("time.time", return_value=time.time() + 31 * 86400):
            self.start().finish("succeeded", self.metrics(terminal=True))
        self.assertTrue((moved / "row.json").exists())

    def test_linked_and_unrelated_files_survive_refusal_then_recovery(self):
        direct.set_enabled(self.data, True)
        (marker,) = self.files()
        copy = self.home / "link"
        os.link(marker, copy)
        original = copy.read_bytes()
        for enabled in (True, False):
            with self.assertRaises(ValueError):
                direct.set_enabled(self.data, enabled)
        with self.assertRaises(ValueError):
            direct.begin(self.data, "terminal", "test")
        self.assertEqual(self.view()["status"], "unavailable")
        self.assertEqual(marker.read_bytes(), original)
        copy.unlink()
        marker.write_bytes(b"unrelated content")
        for enabled in (True, False):
            with self.assertRaises(ValueError):
                direct.set_enabled(self.data, enabled)
        self.assertEqual(marker.read_bytes(), b"unrelated content")
        marker.write_bytes(original)
        writer = self.start()
        (path,) = self.data.rglob("row.json")
        os.link(path, copy)
        with self.assertRaises(ValueError):
            writer.sample(self.metrics())
        self.assertEqual(self.view(), dict(status="ok", limited=True, rows=[]))
        copy.unlink()
        writer.finish("succeeded", self.metrics(terminal=True))
        self.assertEqual(self.row()["state"], "succeeded")

    def test_only_typed_counters_and_known_kinds_can_reach_disk(self):
        writer = self.start()
        before = self.files()
        for source, kind in (
            ("privatemarker", "test"),
            ("terminal", "unittest"),
            ("switchyard", "test"),
            ("terminal", "privatemarker"),
        ):
            with self.assertRaises(ValueError):
                direct.begin(self.data, source, kind)
        for key, value in (
            ("started_at_unix_s", True),
            ("elapsed_seconds", float("inf")),
            ("cpu_seconds", float("nan")),
            ("cpu_seconds", -1),
            ("total_processes", False),
            ("total_processes", 3.5),
            ("peak_commit_bytes", 2**64),
            ("elapsed_seconds", "privatemarker"),
            ("finished_at_unix_s", time.time()),
            ("args", "privatemarker"),
        ):
            with self.subTest(key=key, value=value):
                with self.assertRaises((TypeError, ValueError)):
                    writer.sample(self.metrics() | {key: value})
        with self.assertRaises(ValueError):
            writer.finish("privatemarker", self.metrics(terminal=True))
        self.assertEqual(before, self.files())
        self.assertEqual(self.row()["state"], "abandoned")
        self.assertNotIn("privatemarker", repr(self.files()))

    def test_corrupt_rows_are_excluded_without_reflecting_content(self):
        writer = self.start()
        (path,) = self.data.rglob("row.json")
        valid = path.read_bytes()
        self.start(kind="build").finish("failed", self.metrics(terminal=True))
        series, key, fields = json.loads(valid)
        bad = [
            b"privatemarker",
            b"X" * 1025,
            json.dumps([series, key, fields | dict(state="abandoned")]).encode(),
        ]
        for change in (
            dict(state="privatemarker"),
            dict(args="privatemarker"),
            dict(total_processes=True),
            dict(cpu_seconds=float("inf")),
            dict(elapsed_seconds=-1),
            dict(kind="vitest"),
        ):
            bad.append(json.dumps([series, key, fields | change]).encode())
        for content in bad:
            with self.subTest(content=content):
                path.write_bytes(content)
                view = self.view()
                self.assertTrue(view["limited"])
                self.assertEqual([r["kind"] for r in view["rows"]], ["build"])
                self.assertNotIn("privatemarker", repr(view))
                with self.assertRaises(ValueError):
                    writer.sample(self.metrics())
                self.assertEqual(path.read_bytes(), content)
        path.write_bytes(valid)
        writer.finish("succeeded", self.metrics(terminal=True))
        self.assertFalse(self.view()["limited"])

    def test_read_policy_at_every_level_and_read_failures(self):
        self.start()
        files = self.files()
        (row,) = self.data.rglob("row.json")
        (owner,) = self.data.rglob("owner")
        (marker,) = self.data.rglob("enabled")
        for denied in (
            self.data,
            marker.parent,
            marker,
            row.parent.parent,
            row.parent,
            row,
            owner,
        ):
            with self.subTest(denied=denied):
                self.policy.check_read = lambda path: path == denied
                with (
                    patch.object(windows, "read", wraps=windows.read) as read,
                    patch.object(
                        windows, "lease_held", wraps=windows.lease_held
                    ) as probe,
                ):
                    view = self.view()
                    self.assertEqual(view["rows"], [])
                    self.assertTrue(view["limited"])
                    self.assertNotIn(denied, [c.args[0] for c in read.call_args_list])
                    probe.assert_not_called()
        self.policy.check_read = lambda path: None
        with patch("os.scandir", side_effect=PermissionError("privatemarker")):
            self.assertEqual(
                self.view(), dict(status="unavailable", limited=True, rows=[])
            )
        self.assertEqual(self.files(), files)
        self.assertEqual(self.row()["state"], "running")

    def test_stop_during_row_read_prevents_the_next_native_probe(self):
        self.start()
        read = windows.read
        stopped = False

        def interrupt(path, **kwargs):
            nonlocal stopped
            value = read(path, **kwargs)
            if path.name == "row.json":
                stopped = True
            return value

        with (
            patch.object(windows, "read", interrupt),
            patch.object(windows, "lease_held") as probe,
        ):
            self.assertEqual(self.view(stopped=lambda: stopped)["rows"], [])
            self.assertTrue(stopped)
            probe.assert_not_called()

    def test_reenabled_mid_observation_discards_all_old_rows(self):
        self.start()
        probe = windows.lease_held

        def reset(path):
            direct.set_enabled(self.data, False)
            direct.set_enabled(self.data, True)
            return probe(path)

        with patch.object(windows, "lease_held", reset):
            self.assertEqual(
                self.view(), dict(status="unavailable", limited=True, rows=[])
            )
        self.assertEqual(self.view(), dict(status="ok", limited=False, rows=[]))

    def test_churning_directory_is_bounded_and_same_writer_never_counts_twice(self):
        self.start()
        (path,) = self.data.rglob("row.json")
        with os.scandir(path.parent.parent) as stream:
            entry = next(stream)
        seen = []

        def entries():
            for _ in range(1026):
                seen.append(entry)
                yield entry

        with patch("os.scandir", return_value=nullcontext(entries())):
            view = self.view()
        self.assertLessEqual(len(seen), 1025)
        self.assertTrue(view["limited"])
        self.assertEqual(len(view["rows"]), 1)

    def test_successful_replace_with_lost_reply_stays_terminal(self):
        writer = self.start()
        replace = os.replace

        def lost_reply(src, dst):
            replace(src, dst)
            raise OSError

        with patch("os.replace", lost_reply):
            with self.assertRaises(OSError):
                writer.finish("succeeded", self.metrics(terminal=True))
        writer.finish("failed", self.metrics(terminal=True))
        self.assertEqual(self.row()["state"], "succeeded")

    def test_withdrawal_during_expiry_scan_prevents_deletion(self):
        self.start().close()
        (expired,) = self.data.rglob("row.json")
        writer = self.start()
        scandir = os.scandir
        revoked = False

        def withdraw(path):
            nonlocal revoked
            if not revoked:
                direct.set_enabled(self.data, False)
                revoked = True
            return scandir(path)

        with (
            patch("time.time", return_value=time.time() + 31 * 86400),
            patch("os.scandir", withdraw),
        ):
            writer.finish("succeeded", self.metrics(terminal=True))
        self.assertTrue(revoked)
        self.assertFalse(direct.active(self.data))
        self.assertTrue(expired.exists())

    def test_failed_enable_leaves_no_generation_or_consent_then_retries(self):
        with patch("os.rename", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                direct.set_enabled(self.data, True)
        self.assertEqual(self.view(), dict(status="disabled", limited=False, rows=[]))
        self.assertEqual(list((self.data / "direct").iterdir()), [])
        self.start().finish("succeeded", self.metrics(terminal=True))
        self.assertEqual(self.row()["state"], "succeeded")
