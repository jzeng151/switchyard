"""Only private profiles, generated direct rows and CLI workloads."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from switchyard import direct, shadow

GIB = 1024**3


def row(start=101, duration=2, cpu=4, peak=10, state="succeeded", kind="build"):
    return dict(
        source="terminal",
        kind=kind,
        state=state,
        started_at_unix_s=start,
        finished_at_unix_s=start + duration,
        elapsed_seconds=duration,
        cpu_seconds=cpu,
        total_processes=1,
        peak_commit_bytes=peak,
    )


def readings(*states):
    return [(100.6 + i * 0.4, 100.75 + i * 0.4, s) for i, s in enumerate(states)]


class Decisions(unittest.TestCase):
    def test_thresholds_and_missing_data(self):
        def pressure(cpu=0, ram=4 * GIB, commit=4 * GIB):
            return shadow.pressure(
                dict(
                    cpu_percent=cpu,
                    available_ram_bytes=ram,
                    available_commit_bytes=commit,
                )
            )

        self.assertEqual(pressure(79.9), "clear")
        self.assertEqual(pressure(80), "pressure")
        self.assertEqual(pressure(0, 4 * GIB - 1), "pressure")
        self.assertEqual(pressure(commit=0), "pressure")
        for cpu in [None, False, -1, 101, float("nan")]:
            self.assertEqual(pressure(cpu), "unknown")
        self.assertEqual(pressure(100, commit=None), "unknown")

    def test_only_prior_complete_history_can_classify(self):
        def decision(*history):
            return shadow.compare(
                list(history), [row()], readings("pressure", "pressure", "clear")
            )["groups"][0]["decision"]

        heavy = row(start=80)
        light = row(start=80, cpu=0.05)
        self.assertEqual(decision(heavy, heavy), "unknown")
        self.assertEqual(decision(heavy, heavy, row(start=80, peak=None)), "unknown")
        self.assertEqual(decision(heavy, heavy, row(start=80, kind="test")), "unknown")
        self.assertEqual(decision(*[light] * 3), "fast_path")
        for historic in (
            row(80, cpu=2),
            row(80, 10, cpu=0.01),
            row(80, cpu=0, peak=512 * 1024**2),
        ):
            self.assertEqual(decision(*[historic] * 3), "would_wait")
        self.assertEqual(decision(heavy, heavy, row(start=101)), "unknown")

    def test_distinguish_pressure_after_launch_and_time_to_clear(self):
        history = [row(80)] * 3
        points = readings("pressure", "pressure", "clear", "pressure")
        result = shadow.compare(history, [row(), row(start=101.7, duration=1)], points)
        groups = {g["decision"]: g for g in result["groups"]}
        self.assertEqual(
            groups["would_wait"],
            dict(
                source="terminal",
                kind="build",
                decision="would_wait",
                count=1,
                pressure=1,
                clear=0,
                unknown=0,
                recovered=1,
                wait_ms_sum=550,
            ),
        )
        self.assertEqual(groups["would_start"]["pressure"], 1)
        self.assertEqual(groups["would_start"]["recovered"], 0)

    def test_no_lookahead_no_invented_measurement(self):
        history = [row(80)] * 3
        for points in (
            readings("pressure", "unknown", "clear"),
            readings("pressure"),
            [(100.7, 101.1, "clear")],
            [(98, 98.5, "clear")],
        ):
            group = shadow.compare(
                history, [row(duration=0.25)], points, window=(98, 104)
            )["groups"][0]
            self.assertEqual(group["unknown"], 1)
            self.assertEqual(group["recovered"], 0)
        # Neither straddling nor post-exit samples can prove in-run pressure.
        group = shadow.compare(
            history,
            [row(duration=0.2)],
            [(100.9, 101.1, "pressure"), (101.3, 101.6, "clear")],
        )["groups"][0]
        self.assertEqual(group["decision"], "unknown")
        self.assertEqual(group["unknown"], 1)
        self.assertFalse(
            shadow.compare(history, [row(start=81)], readings("clear", "pressure"))[
                "groups"
            ]
        )

    def test_sample_ending_at_launch_is_not_prelaunch_evidence(self):
        points = [(100.8, 101, "pressure"), (101.1, 101.3, "clear")]
        report = shadow.compare([row(80)] * 3, [row()], points)
        (group,) = report["groups"]
        self.assertEqual(group["decision"], "unknown")
        self.assertEqual(group["recovered"], 0)
        self.assertEqual(group["clear"], 1)


class ShadowWindow(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.home / "plugin-data" / "switchyard"
        self.env = dict(os.environ, HERMES_HOME=str(self.home))
        self.cmd = [
            sys.executable,
            "-I",
            "-B",
            str(Path(direct.__file__).with_name("track.py")),
        ]
        self.policy = SimpleNamespace(check_read=lambda p: None)

    def cli(self, *args, code=0):
        r = subprocess.run(
            [*self.cmd, *args],
            capture_output=True,
            cwd=self.home,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(r.returncode, code, r.stderr)
        return r.stdout

    def test_ordinary_explicit_capture_and_recovery(self):
        for value in ["0", "-1", "1.5", "060", "3601", "abc"]:
            self.cli("shadow", "--seconds", value, code=2)
        self.cli("shadow", "--seconds", "2", "--", "whoami.exe", code=2)
        self.cli("shadow", "--seconds", "2", code=125)
        self.assertEqual(json.loads(self.cli("shadow")), {"status": "disabled"})
        self.assertFalse(self.data.exists())
        self.cli("enable")
        self.assertEqual(json.loads(self.cli("shadow")), {"status": "empty"})
        r = json.loads(self.cli("shadow", "--seconds", "2"))
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["groups"], [])
        self.assertEqual(json.loads(self.cli("shadow")), r)
        self.cli("disable")
        self.cli("enable")
        self.assertEqual(json.loads(self.cli("shadow")), {"status": "empty"})

    def test_busy_reader_policy_corruption_and_expiry(self):
        from switchyard import shadow_window as windows

        direct.set_enabled(self.data, True)
        path = self.data / "direct" / "shadow.json"
        report = windows.capture(self.data, self.policy, 2)
        original = path.read_bytes()
        self.policy.check_read = lambda p: p == path
        self.assertEqual(
            windows.read(self.data, self.policy), {"status": "unavailable"}
        )
        self.policy.check_read = lambda p: None
        now = time.time()
        with patch("time.time", return_value=now + 31 * 86400):
            self.assertEqual(
                windows.read(self.data, self.policy), {"status": "expired"}
            )
        token, record = json.loads(original)
        for invalid in [
            b"{}",
            json.dumps([token, dict(record, private="private text")]).encode(),
            json.dumps([token, dict(record, groups=[{"kind": "ignore"}])]).encode(),
        ]:
            path.write_bytes(invalid)
            self.assertEqual(
                windows.read(self.data, self.policy), {"status": "unavailable"}
            )
        path.write_bytes(original)
        self.assertEqual(windows.read(self.data, self.policy), report)
        self.assertEqual(original, path.read_bytes())

    def test_real_wrapper_starts_under_pressure_and_recovers(self):
        from switchyard import shadow_window

        direct.set_enabled(self.data, True)
        for i in range(3):
            writer = direct.begin(self.data, "terminal", "build")
            metrics = row(time.time() - 10 - i)
            writer.finish(
                "succeeded",
                {
                    key: value
                    for key, value in metrics.items()
                    if key not in ("state", "kind", "source")
                },
            )
        process = None

        def launch():
            nonlocal process
            process = subprocess.Popen(
                [
                    *self.cmd,
                    "run",
                    "--kind",
                    "build",
                    "--",
                    sys.executable,
                    "-I",
                    "-B",
                    "-c",
                    "from pathlib import Path;import time;Path('started').touch();print(42,flush=True);time.sleep(2)",
                ],
                cwd=self.home,
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

        observed = False

        def pressure_then_clear():
            nonlocal observed
            cpu = 0 if observed else 99
            observed = (self.home / "started").exists()
            return dict(
                cpu_percent=cpu,
                available_ram_bytes=8 * GIB,
                available_commit_bytes=8 * GIB,
            )

        try:
            with patch.object(
                shadow_window.windows, "headroom", side_effect=pressure_then_clear
            ):
                report = shadow_window.capture(self.data, self.policy, 4, ready=launch)
        finally:
            if process is not None:
                out, err = process.communicate(timeout=10)
        self.assertEqual((process.returncode, out.strip(), err), (0, b"42", b""))
        self.assertEqual(shadow_window.read(self.data, self.policy), report)
        (group,) = report["groups"]
        self.assertEqual(group["decision"], "would_wait")
        self.assertEqual(group["pressure"], 1)
        self.assertEqual(group["recovered"], 1)
        self.assertGreater(group["wait_ms_sum"], 0)

    def test_lost_final_publication_is_excluded_not_a_confident_start(self):
        from switchyard import shadow_window

        direct.set_enabled(self.data, True)

        def lose_writer():
            writer = direct.begin(self.data, "terminal", "render")
            try:
                writer.sample(
                    dict(
                        started_at_unix_s=time.time(),
                        finished_at_unix_s=None,
                        elapsed_seconds=0.01,
                        cpu_seconds=0,
                        total_processes=1,
                        peak_commit_bytes=200,
                    )
                )
            finally:
                writer.close()

        report = shadow_window.capture(self.data, self.policy, 2, ready=lose_writer)
        self.assertEqual(report["excluded"], 1)
        self.assertEqual(report["groups"], [])
        self.assertEqual(shadow_window.read(self.data, self.policy), report)

    def test_revocation_at_last_policy_check_withholds_report(self):
        from switchyard import shadow_window

        direct.set_enabled(self.data, True)
        shadow_window.capture(self.data, self.policy, 2)
        checks = 0

        def change(path):
            nonlocal checks
            if path.name == "shadow.json":
                checks += 1
                if checks == 2:
                    direct.set_enabled(self.data, False)
                    direct.set_enabled(self.data, True)

        self.policy.check_read = change
        self.assertEqual(
            shadow_window.read(self.data, self.policy), {"status": "unavailable"}
        )
        self.assertEqual(checks, 2)

    def test_interrupted_and_concurrent_observation_preserve_last_success(self):
        from switchyard import shadow_window

        direct.set_enabled(self.data, True)
        result = shadow_window.capture(self.data, self.policy, 2)

        def interrupt():
            self.assertEqual(shadow_window.read(self.data, self.policy), result)
            with self.assertRaises(OSError):
                shadow_window.capture(self.data, self.policy, 2)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            shadow_window.capture(self.data, self.policy, 2, ready=interrupt)
        self.assertEqual(shadow_window.read(self.data, self.policy), result)
        with patch.object(shadow_window.windows, "headroom", side_effect=OSError):
            recovered = shadow_window.capture(self.data, self.policy, 2)
        self.assertGreater(recovered["samples"], 0)
        self.assertEqual(recovered["missing_samples"], recovered["samples"])
        self.assertEqual(shadow_window.read(self.data, self.policy), recovered)

    def test_revocation_during_window_discards_all_observations(self):
        from switchyard import shadow_window as windows

        direct.set_enabled(self.data, True)

        def change_consent():
            direct.set_enabled(self.data, False)
            direct.set_enabled(self.data, True)
            return {}

        with patch.object(windows.windows, "headroom", side_effect=change_consent):
            with self.assertRaises(ValueError):
                windows.capture(self.data, self.policy, 2)
        self.assertEqual(windows.read(self.data, self.policy), {"status": "empty"})
        self.assertFalse((self.data / "direct" / "shadow.json").exists())

    def test_clock_rollback_cannot_replay_an_old_completion_as_a_new_start(self):
        from switchyard import shadow_window

        direct.set_enabled(self.data, True)
        previous = shadow_window.capture(self.data, self.policy, 2)
        # Only this writer observes the advanced time; the host clock never changes.
        real_time = time.time
        ahead = real_time() + 5
        with patch("time.time", return_value=ahead):
            writer = direct.begin(self.data, "terminal", "build")
            writer.finish(
                "succeeded",
                dict(
                    started_at_unix_s=ahead - 1,
                    finished_at_unix_s=ahead,
                    elapsed_seconds=1,
                    cpu_seconds=1,
                    total_processes=1,
                    peak_commit_bytes=32,
                ),
            )
        self.cli("shadow", "--seconds", "6", code=125)
        self.assertEqual(shadow_window.read(self.data, self.policy), previous)
        with patch("time.time", side_effect=lambda: real_time() + 10):
            recovered = shadow_window.capture(self.data, self.policy, 2)
            self.assertEqual(recovered["groups"], [])
