"""Use the same supervisor entry point the Hermes adapter invokes."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "switchyard"


class Runner(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch, prefix="switch yard ")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.root = self.path / "project with spaces"
        (self.root / "tests").mkdir(parents=True)
        self.source = self.root / "tests" / "test_task.py"
        self.job = self.path / "job"
        self.job.mkdir()

    def start(self, body, timeout=20):
        self.source.write_text(
            "import unittest, os, sys, time, subprocess\nfrom pathlib import Path\n"
            "class Demo(unittest.TestCase):\n    def test_it(self):\n"
            + "".join("        " + line + "\n" for line in body.splitlines()),
            encoding="utf8",
        )
        self.assertTrue(
            (PLUGIN / "supervise.py").is_file(),
            "No managed runner for the unittest recipe",
        )
        from switchyard import runner

        self.runtime = runner
        runner.authorize(self.job, self.root, timeout)
        self.proc = subprocess.Popen(
            runner.command(self.job, self.root, timeout),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.reap)

    def reap(self):
        if self.proc.poll() is None:
            (self.job / "cancel").touch()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc.communicate(timeout=6)

    def result(self):
        out, err = self.proc.communicate(timeout=20)
        self.assertTrue((self.job / "result.json").exists(), (out, err))
        return self.runtime.status(self.job)

    def test_gateway_base_python_can_run_vitest_without_site_packages(self):
        import shutil
        from unittest.mock import patch

        from switchyard import runner

        (self.root / "package.json").write_text("{}")
        entry = self.root / "node_modules/vitest/vitest.mjs"
        entry.parent.mkdir(parents=True)
        entry.write_text(
            'console.log(process.argv.slice(2).join(" "));console.error("ok")'
        )
        plan = runner.resolve(self.root, "vitest", shutil.which("node.exe"))
        # A private ._pth keeps site packages out without adding an unapproved
        # -S flag to the supervisor command. Load the original base runtime.
        base = Path(sys._base_executable)
        python = self.path / "python.exe"
        shutil.copyfile(base, python)
        python.with_suffix("._pth").write_text(
            f"{base.parent / 'Lib'}\n{base.parent / 'DLLs'}\n", encoding="utf8"
        )
        with patch.object(sys, "executable", str(python)):
            runner.authorize(self.job, self.root, 15, plan)
            argv = runner.command(self.job, self.root, 15, plan)
        wrong = subprocess.run(
            [sys.executable, *argv[1:]], capture_output=True, timeout=10
        )
        self.assertEqual(wrong.returncode, 64, wrong.stderr)
        self.assertFalse((self.job / "owner").exists())
        env = {**os.environ, "PATH": f"{base.parent};{os.environ['PATH']}"}
        proc = subprocess.run(argv, capture_output=True, timeout=20, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = runner.status(self.job)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["stdout"].strip(), "run --maxWorkers=2")
        self.assertEqual(result["stderr"].strip(), "ok")
        self.assertTrue(result["tree_empty"] and result["output_complete"])
        self.assert_final_metrics(result, 1)

    def test_missing_native_runtime_reports_failure_without_starting(self):
        import json
        import shutil
        from unittest.mock import patch

        from switchyard import panel, runner

        package = self.path / "copy"
        shutil.copytree(PLUGIN, package, ignore=shutil.ignore_patterns("__pycache__"))
        (package / "native.py").write_text('raise ImportError("private details")')
        self.source.write_text('from pathlib import Path; Path("ran").touch()')
        job = self.path / ("a" * 32)
        job.mkdir()
        runner.publish(job / "session.json", {"session": "test", "recipe": "unittest"})
        with patch.object(runner, "__file__", str(package / "runner.py")):
            runner.authorize(job, self.root, 10)
            argv = runner.command(job, self.root, 10)
        proc = subprocess.run(argv, capture_output=True, timeout=15)
        result = runner.status(job)
        self.assertEqual(result["state"], "startup_failed", proc.stderr)
        self.assertEqual(proc.returncode, 125)
        self.assertIsNone(result["exit_code"])
        self.assertTrue(result["tree_empty"])
        self.assertNotIn("metrics", result)
        self.assertFalse((self.root / "ran").exists())
        self.assertIn("Windows runner", result["error"])
        self.assertIn(result["error"], result["stderr"])
        self.assertIn(result["error"].encode(), proc.stderr)
        self.assertNotIn("private details", json.dumps(result))
        self.assertEqual(
            panel.page(self.path, "test")["jobs"][0]["state"], "startup_failed"
        )
        self.assertEqual(panel.page(self.path, "other")["jobs"], [])
        self.assertNotEqual(
            subprocess.run(argv, capture_output=True, timeout=10).returncode, 0
        )
        self.assertEqual(runner.status(job), result)

    def test_windows_rejects_executable_before_workload_start(self):
        from switchyard import runner

        node = self.path / "node.exe"
        node.write_bytes(b"not a Windows executable")
        (self.root / "package.json").write_text("{}")
        entry = self.root / "node_modules/vitest/vitest.mjs"
        entry.parent.mkdir(parents=True)
        entry.write_text("console.log('should not run')")
        plan = runner.resolve(self.root, "vitest", str(node))
        runner.authorize(self.job, self.root, 15, plan)
        proc = subprocess.run(
            runner.command(self.job, self.root, 15, plan),
            capture_output=True,
            timeout=20,
        )
        result = runner.status(self.job)
        self.assertEqual(result["state"], "startup_failed", result)
        self.assertEqual(proc.returncode, 125)
        self.assertIn("Windows error", result["stderr"])
        self.assertTrue(result["tree_empty"])
        self.assertIsNone(result["exit_code"])
        self.assertNotIn("metrics", result)

    def test_fixed_node_entrypoints_and_limits(self):
        from switchyard import runner
        import shutil

        (self.root / "tests").rmdir()
        (self.root / "package.json").write_text("{}")
        for name, path, flags in [
            ("vitest", "vitest/vitest.mjs", "run --maxWorkers=2"),
            ("playwright", "@playwright/test/cli.js", "test --workers=1"),
        ]:
            with self.subTest(name=name):
                entry = self.root / "node_modules" / path
                entry.parent.mkdir(parents=True)
                entry.write_text(
                    'console.log(process.argv.slice(2).join(" "));console.error("err-tail");process.exitCode=7'
                )
                job = self.path / name
                job.mkdir()
                plan = runner.resolve(self.root, name, shutil.which("node.exe"))
                runner.authorize(job, self.root, 10, plan)
                p = subprocess.run(
                    runner.command(job, self.root, 10, plan),
                    capture_output=True,
                    timeout=15,
                )
                r = runner.status(job)
                self.assertEqual(
                    (p.returncode, r["state"], r["exit_code"], r["tree_empty"]),
                    (7, "failed", 7, True),
                )
                self.assertEqual(
                    (r["stdout"].strip(), r["stderr"].strip()), (flags, "err-tail")
                )

    def test_removed_script_makes_grant_terminal_without_launch(self):
        import shutil
        from switchyard import runner

        package = self.root / "package.json"
        package.write_text('{"scripts":{"test":"node smoke.cjs"}}')
        plan = runner.resolve(self.root, "npm-test", shutil.which("node.exe"))
        runner.authorize(self.job, self.root, 12, plan)
        argv = runner.command(self.job, self.root, 12, plan)
        package.write_text("{}")
        proc = subprocess.run(argv, capture_output=True, timeout=12)
        self.assertNotEqual(proc.returncode, 0)
        result = runner.status(self.job)
        self.assertEqual(result["state"], "approval_changed")
        self.assertNotIn("metrics", result)
        self.assertIsNone(result["exit_code"])
        self.assertTrue(result["tree_empty"])

    def test_build_grant_invalidated_by_new_postbuild(self):
        import json
        import shutil
        from switchyard import runner

        package = self.root / "package.json"
        data = {"scripts": {"build": "node make.cjs"}}
        (self.root / "make.cjs").write_text('require("fs").writeFileSync("ran","yes")')
        package.write_text(json.dumps(data))

        def approve(job):
            plan = runner.resolve(self.root, "npm-build", shutil.which("node.exe"))
            runner.authorize(job, self.root, 12, plan)
            return runner.command(job, self.root, 12, plan)

        argv = approve(self.job)
        data["scripts"]["postbuild"] = "node make.cjs"
        package.write_text(json.dumps(data))
        p = subprocess.run(argv, capture_output=True, timeout=16)
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(runner.status(self.job)["state"], "approval_changed")
        self.assertFalse((self.root / "ran").exists())
        retry = self.path / "fresh"
        retry.mkdir()
        p = subprocess.run(approve(retry), capture_output=True, timeout=16)
        self.assertEqual(p.returncode, 0, runner.status(retry))
        self.assertEqual((self.root / "ran").read_text(), "yes")

    def test_finished_metrics_include_exited_worker(self):
        (self.root / "busy.py").write_text(
            "import time\n"
            "memory = bytearray(48 * 1024 * 1024)\n"
            "end = time.process_time() + .25\n"
            "while time.process_time() < end: pass\n"
        )
        before = time.time()
        self.start('subprocess.run([sys.executable, "-I", "busy.py"], check=True)')
        result = self.result()
        self.assertEqual(result["state"], "succeeded")
        self.assertIn("metrics", result)
        m = result["metrics"]
        self.assertLessEqual(before, m["started_at_unix_s"])
        self.assertLess(m["started_at_unix_s"], m["finished_at_unix_s"])
        self.assertLessEqual(m["finished_at_unix_s"], time.time())
        self.assertGreater(m["elapsed_seconds"], 0.15)
        self.assertLessEqual(m["elapsed_seconds"], time.time() - before + 0.05)
        self.assertGreaterEqual(m["total_processes"], 2)
        self.assertGreaterEqual(m["peak_commit_bytes"], 48 * 1024 * 1024)
        self.assertGreater(m["cpu_seconds"], 0.2)
        self.assertLess(m["cpu_seconds"], m["elapsed_seconds"] * 3)
        self.assertEqual(self.runtime.status(self.job)["metrics"], m)

    def test_unavailable_peak_does_not_replace_workload_failure(self):
        from unittest.mock import patch

        from switchyard import native, runner, supervise

        query = native.query

        def unavailable(job, kind):
            if kind == native.EXTENDED_LIMITS:
                raise OSError("peak unavailable")
            return query(job, kind)

        self.source.write_text("import os\nos._exit(7)\n")
        with patch.object(native, "query", unavailable):
            result = supervise.execute(
                self.job, self.root, 10, runner.resolve(self.root)
            )
        self.assertEqual((result["state"], result["exit_code"]), ("failed", 7))
        self.assertTrue(result["tree_empty"] and result["output_complete"])
        self.assertIsNone(result["metrics"]["peak_commit_bytes"])
        self.assertGreaterEqual(result["metrics"]["total_processes"], 1)

    def test_empty_job_counters_are_zero_not_unknown(self):
        from switchyard import native

        job = native.job_object()
        self.addCleanup(native.close, job)
        self.assertEqual(
            native.accounting(job),
            {"cpu_seconds": 0, "total_processes": 0, "peak_commit_bytes": 0},
        )

    def test_old_result_needs_no_metrics_or_migration(self):
        from switchyard import runner

        old = {"state": "failed", "exit_code": 7, "tree_empty": True}
        runner.publish(self.job / "result.json", old)
        self.assertEqual(runner.status(self.job), old)

    def assert_final_metrics(self, result, processes):
        m = result["metrics"]
        self.assertGreaterEqual(m["total_processes"], processes)
        self.assertGreater(m["peak_commit_bytes"], 0)
        self.assertGreaterEqual(m["cpu_seconds"], 0)
        self.assertGreater(m["elapsed_seconds"], 0)
        self.assertGreater(m["finished_at_unix_s"], m["started_at_unix_s"])

    def test_unittest_failure_reports_exit_and_both_streams(self):
        self.start(
            'print("stdout α", flush=True)\nprint("stderr β",file=sys.stderr)\nself.fail("expected failure")'
        )
        r = self.result()
        self.assertEqual(
            (r["state"], r["exit_code"], r["tree_empty"]), ("failed", 1, True)
        )
        self.assertIn("stdout α", r["stdout"])
        self.assertIn("stderr β", r["stderr"])
        self.assertIn("expected failure", r["stderr"])
        self.assert_final_metrics(r, 1)

    def test_large_partial_output_is_bounded_and_labelled(self):
        self.start(
            'os.write(1,b"a"*300000+"OUT終".encode())\nos.write(2,b"b"*300000+"ERR完".encode())\nos._exit(7)'
        )
        r = self.result()
        self.assertEqual(r["exit_code"], 7)
        for key, marker in [("stdout", "OUT終"), ("stderr", "ERR完")]:
            self.assertLessEqual(len(r[key]), 65536)
            self.assertTrue(r[key].endswith(marker))
            self.assertTrue(r[key + "_truncated"])
        self.assertTrue(r["output_complete"])

    def until(self, condition, seconds=8):
        end = time.monotonic() + seconds
        while not condition():
            if time.monotonic() >= end:
                self.fail("event not observed")
            time.sleep(0.02)

    def tree(self, ending="cancel"):
        import psutil

        # Subprocesses have a second independent timeout even if the runner is broken.
        worker = """import os,sys,time
from pathlib import Path
p=Path(sys.argv[1]); p.with_suffix('.pid').write_text(str(os.getpid()))
end=time.monotonic()+15
while time.monotonic()<end:
 for key in ['ready','probe']:
  if Path(key).exists():p.with_suffix('.'+key).touch()
 time.sleep(.02)
"""
        (self.root / "worker.py").write_text(worker)
        control = subprocess.Popen(
            [sys.executable, "-I", "worker.py", "other"], cwd=self.root
        )
        self.addCleanup(control.wait, 5)
        self.addCleanup(control.kill)
        (self.root / "ready").touch()
        (self.root / "parent.py").write_text(
            'import subprocess,sys\nsubprocess.run([sys.executable,"-I","worker.py","owned"],check=True)'
        )
        body = 'child=subprocess.Popen([sys.executable,"-I","parent.py"])\n'
        if ending == "leftover":
            body += (
                'while not Path("owned.ready").exists(): time.sleep(.01)\nos._exit(0)'
            )
        else:
            body += "child.wait()"
        self.start(body, 4 if ending == "timeout" else 22)
        self.until(
            lambda: all(
                (self.root / (k + ".ready")).exists() for k in ["other", "owned"]
            )
        )
        pid = int((self.root / "owned.pid").read_text())
        self.assertTrue(psutil.pid_exists(pid))
        return pid

    def assert_stopped(self, pid):
        import psutil

        (self.root / "probe").touch()
        self.until(lambda: (self.root / "other.probe").exists())
        self.assertFalse((self.root / "owned.probe").exists())
        self.assertFalse(psutil.pid_exists(pid))

    def test_live_snapshot_sharing_conflicts_do_not_delay_cancel_checks(self):
        from unittest.mock import patch

        from switchyard import runner

        path = self.job / "live.json"
        runner.publish(path, {"stdout": "old"}, durable=False)
        with (
            path.open(),
            patch("time.sleep") as sleep,
            self.assertRaises(PermissionError),
        ):
            runner.publish(path, {"stdout": "new"}, durable=False)
        sleep.assert_not_called()
        self.assertEqual(runner.status(self.job)["stdout"], "old")

    def test_silent_run_overlaps_a_second_run(self):
        self.start(
            'if not Path("held").exists():\n'
            '    Path("held").touch()\n'
            '    while not Path("release").exists(): time.sleep(.02)'
        )
        self.until(lambda: (self.root / "held").exists())
        self.until(lambda: "metrics" in self.runtime.status(self.job), 3)
        live = self.runtime.status(self.job)["metrics"]
        self.assertIsNone(live["finished_at_unix_s"])
        self.assertGreaterEqual(live["total_processes"], 1)
        second = self.path / "second"
        second.mkdir()
        self.runtime.authorize(second, self.root, 10)
        subprocess.run(
            self.runtime.command(second, self.root, 10),
            timeout=12,
            capture_output=True,
            check=True,
        )
        inner = self.runtime.status(second)["metrics"]
        (self.root / "release").touch()
        outer = self.result()["metrics"]
        self.assertEqual(live["started_at_unix_s"], outer["started_at_unix_s"])
        self.assertGreater(outer["elapsed_seconds"], live["elapsed_seconds"])
        self.assertLess(outer["started_at_unix_s"], inner["started_at_unix_s"])
        self.assertGreater(outer["finished_at_unix_s"], inner["finished_at_unix_s"])

    def test_cancel_tree_not_control(self):
        pid = self.tree()
        (self.job / "cancel").touch()
        self.until(lambda: self.proc.poll() is not None, 4)
        r = self.result()
        self.assertEqual(r["state"], "cancelled")
        self.assertTrue(r["tree_empty"])
        self.assert_final_metrics(r, 3)
        self.assert_stopped(pid)

    def test_leftover_after_clean_root(self):
        pid = self.tree("leftover")
        r = self.result()
        self.assertEqual((r["exit_code"], r["state"]), (0, "succeeded"))
        self.assertTrue(r["leftovers_ended"] and r["tree_empty"])
        self.assert_final_metrics(r, 3)
        self.assert_stopped(pid)

    def start_survivor(self, timeout=12, near_deadline=False):
        # Hold a child past a successful root exit. Wait for the actual root PID
        # to disappear before cancelling; don't race a sleeping parent.
        import psutil

        self.start(
            "import psutil\n"
            'Path("root.pid").write_text(str(os.getpid()))\n'
            'child=subprocess.Popen([sys.executable,"-I","-c",'
            "\"import time,pathlib;pathlib.Path('awake').touch();time.sleep(10)\"])\n"
            'Path("child.pid").write_text(str(child.pid))\n'
            'while not Path("awake").exists(): time.sleep(.01)\n'
            + (
                f"time.sleep(max(0, psutil.Process().create_time()+{timeout}-.25-time.time()))\n"
                if near_deadline
                else ""
            )
            + "os._exit(0)",
            timeout,
        )
        self.until(lambda: (self.root / "awake").exists())
        pid = int((self.root / "root.pid").read_text())
        child = int((self.root / "child.pid").read_text())
        self.until(lambda: not psutil.pid_exists(pid))
        self.assertTrue(psutil.pid_exists(child))
        return child

    def test_cancel_after_root_exit(self):
        import psutil

        child = self.start_survivor()
        (self.job / "cancel").touch()
        self.assertEqual(self.runtime.status(self.job)["state"], "stopping")
        result = self.result()
        self.assertEqual((result["state"], result["exit_code"]), ("cancelled", 0))
        self.assertEqual(self.proc.returncode, 130)
        self.assertTrue(result["tree_empty"])
        self.assertFalse(psutil.pid_exists(child))

    def test_deadline_during_descendant_grace(self):
        import psutil

        child = self.start_survivor(timeout=3, near_deadline=True)
        result = self.result()
        self.assertEqual((result["state"], result["exit_code"]), ("timed_out", 0))
        self.assertEqual(self.proc.returncode, 124)
        self.assertTrue(result["tree_empty"])
        self.assertFalse(psutil.pid_exists(child))

    def test_timeout_stops_descendants_not_short_wait(self):
        pid = self.tree("timeout")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.proc.wait(0.05)
        self.assertIsNone(self.proc.poll())
        self.until(lambda: self.proc.poll() is not None, 7)
        r = self.result()
        self.assertEqual(r["state"], "timed_out")
        self.assertTrue(r["tree_empty"])
        self.assert_final_metrics(r, 3)
        self.assertGreaterEqual(r["metrics"]["elapsed_seconds"], 4)
        self.assert_stopped(pid)

    def test_startup_grace_begins_at_approval_not_submission(self):
        from unittest.mock import patch
        from switchyard import panel, runner

        job = self.path / ("a" * 32)
        job.mkdir()
        runner.publish(job / "session.json", {"session": "one"})
        approved_at = job.stat().st_ctime + 120
        with patch("time.time", return_value=approved_at):
            runner.authorize(job, self.root, 10)
            self.assertEqual(runner.status(job)["state"], "starting")
            self.assertEqual(
                panel.page(self.path, "one")["jobs"][0]["state"], "starting"
            )
        with patch("time.time", return_value=approved_at + 61):
            self.assertEqual(runner.status(job)["state"], "cleanup_unverified")

    def test_large_node_project_tracks_edits_beyond_the_old_sample_limit(self):
        from switchyard.inputs import compare, fingerprint

        docs = self.root / "docs"
        docs.mkdir()
        report = docs / "audit.json"
        with report.open("wb") as file:
            file.truncate(53_000_000)
        source = self.root / "web.ts"
        source.write_text("v1")
        prior = fingerprint(self.root, "vitest")
        self.assertEqual(compare(prior, fingerprint(self.root, "vitest")), "unchanged")
        source.write_text("v2")
        changed = fingerprint(self.root, "vitest")
        self.assertEqual(compare(prior, changed), "changed")
        with report.open("r+b") as file:
            file.seek(-1, os.SEEK_END)
            file.write(b"1")
        self.assertEqual(compare(changed, fingerprint(self.root, "vitest")), "changed")

    def test_oversized_node_sample_never_falls_back_to_a_prefix(self):
        from switchyard.inputs import fingerprint

        report = self.root / "large.json"
        with report.open("wb") as file:
            file.truncate(256_000_001)
        self.assertIsNone(fingerprint(self.root, "vitest"))
        report.write_text("{}")
        self.assertTrue(fingerprint(self.root, "vitest"))

    def test_bad_grant_times_do_not_look_like_a_fresh_launch(self):
        from switchyard import runner

        for issued in (
            None,
            "bad",
            True,
            10**400,
            time.time() + 3600,
            time.time() - 61,
        ):
            with self.subTest(issued=issued):
                runner.publish(self.job / "grant.json", {"issued": issued})
                self.assertEqual(runner.status(self.job)["state"], "cleanup_unverified")
        runner.authorize(self.job, self.root, 10)
        self.assertEqual(runner.status(self.job)["state"], "starting")

    def test_status_cannot_claim_the_supervisors_startup_byte(self):
        import _winapi
        import msvcrt
        from unittest.mock import patch

        from switchyard import panel, runner

        job = self.path / ("a" * 32)
        job.mkdir()
        runner.publish(job / "session.json", {"session": "one"})
        runner.authorize(job, self.root, 10)
        lock = msvcrt.locking
        with (job / "owner").open("x+b") as owner:
            # Creation and the supervisor's one nonblocking lock are separate.
            # If a reader takes that byte, run the supervisor step before the
            # reader closes its handle, not after the conflict has disappeared.
            def interleave(fd, mode, count):
                lock(fd, mode, count)
                lock(owner.fileno(), msvcrt.LK_NBLCK, 1)

            with patch.object(msvcrt, "locking", side_effect=interleave) as probe:
                self.assertEqual(runner.status(job)["state"], "cleanup_unverified")
                self.assertEqual(
                    panel.page(self.path, "one")["jobs"][0]["state"],
                    "cleanup_unverified",
                )
                probe.assert_not_called()
                lock(owner.fileno(), msvcrt.LK_NBLCK, 1)
                for path in (job, Path(_winapi.GetShortPathName(str(job)))):
                    self.assertEqual(runner.status(path)["state"], "running")
                (job / "cancel").touch()
                self.assertEqual(runner.status(job)["state"], "stopping")
                probe.assert_not_called()
        self.assertEqual(runner.status(job)["state"], "cleanup_unverified")
        runner.publish(job / "result.json", {"state": "timed_out", "tree_empty": True})
        self.assertEqual(runner.status(job), {"state": "timed_out", "tree_empty": True})

    def test_invalid_owner_is_not_startup_or_a_running_lease(self):
        from switchyard import runner

        runner.authorize(self.job, self.root, 10)
        owner = self.job / "owner"
        owner.write_bytes(b"invalid")
        self.assertEqual(runner.status(self.job)["state"], "cleanup_unverified")
        owner.write_bytes(b"")
        (self.path / "linked").hardlink_to(owner)
        with self.assertRaises(ValueError):
            runner.lease_held(self.job)
        self.assertEqual(runner.status(self.job)["state"], "cleanup_unverified")

    def test_supervisor_loss_is_not_a_completed_run(self):
        import psutil

        pid = self.tree()
        self.proc.kill()
        self.proc.wait(timeout=5)
        self.until(lambda: not psutil.pid_exists(pid))
        self.assert_stopped(pid)
        r = self.runtime.status(self.job)
        self.assertEqual(r["state"], "cleanup_unverified")
        self.assertIsNone(r.get("metrics", {}).get("finished_at_unix_s"))

    def test_edit_between_approval_and_launch_is_not_an_edit_during_execution(self):
        from switchyard import runner

        source = "import unittest\nclass Example(unittest.TestCase):\n    def test_version(self):\n        print('OLD')\n        self.assertTrue(True)\n"
        self.source.write_text(source)
        runner.authorize(self.job, self.root, 10)
        self.source.write_text(source.replace("OLD", "NEW").replace("True)", "False)"))
        run = subprocess.run(
            runner.command(self.job, self.root, 10), capture_output=True, timeout=15
        )
        result = runner.status(self.job)
        self.assertEqual(run.returncode, 1)
        self.assertIn("NEW", result["stdout"])
        self.assertEqual(result["inputs"], "unchanged")
        self.assertEqual(result.get("inputs_before_launch"), "changed")
        self.assertIn(b"before launch: changed", run.stdout)

    def test_unavailable_start_sample_does_not_discard_the_finish_sample(self):
        from switchyard import runner

        self.source.write_text(
            "from pathlib import Path\nimport unittest\nclass Example(unittest.TestCase):\n    def test_it(self): Path('tests/oversize.py').unlink()\n"
        )
        with (self.root / "tests/oversize.py").open("wb") as file:
            file.truncate(32_000_001)
        runner.authorize(self.job, self.root, 10)
        run = subprocess.run(
            runner.command(self.job, self.root, 10), capture_output=True, timeout=15
        )
        result = runner.status(self.job)
        self.assertEqual(run.returncode, 0)
        self.assertIsNone(result["start_fingerprint"])
        self.assertTrue(result["end_fingerprint"])
        self.assertEqual(
            (result["inputs_before_launch"], result["inputs"]), ("unknown", "unknown")
        )

    def test_input_changes_and_live_logs(self):
        self.start(
            'print("ready",flush=True)\nPath("started").touch()\nwhile not Path("done").exists(): time.sleep(.03)'
        )
        self.until(lambda: (self.root / "started").exists())
        self.source.write_text("# edited", encoding="utf8")
        self.until(
            lambda: "ready" in self.runtime.status(self.job).get("stdout", ""), 2
        )
        (self.root / "done").touch()
        r = self.result()
        self.assertEqual(r["state"], "succeeded")
        self.assertEqual(r["inputs"], "changed")
        self.assertEqual(r["inputs_before_launch"], "unchanged")

    def test_cancellation_before_launch_never_executes(self):
        (self.job / "cancel").touch()
        self.start('Path("ran").touch()')
        r = self.result()
        self.assertFalse((self.root / "ran").exists())
        self.assertEqual(r["state"], "cancelled")
        self.assertNotIn("metrics", r)
        self.assertEqual(
            (r["inputs_before_launch"], r["inputs"]), ("unknown", "unknown")
        )
        self.assertIsNone(r["exit_code"])

    def test_failed_job_assignment_cannot_start_code(self):
        from switchyard import native

        with open(os.devnull, "wb") as f, open(os.devnull, "wb") as g:
            with self.assertRaises(OSError):
                native.launch(
                    0,
                    [sys.executable, "-I", "-c", 'open("ran","w").close()'],
                    self.root,
                    f.fileno(),
                    g.fileno(),
                )
        self.assertFalse((self.root / "ran").exists())

    def test_stale_or_mismatched_approval(self):
        import json

        from switchyard import runner

        grant = self.job / "grant.json"
        self.source.write_text(
            'import unittest\nfrom pathlib import Path\nPath("ran").touch()\n'
            "class Demo(unittest.TestCase):\n    def test_ok(self): pass\n"
        )
        runner.authorize(self.job, self.root, 20)

        argv = runner.command(self.job, self.root, 20)
        valid = json.loads(grant.read_text())

        def denied(command):
            p = subprocess.run(command, capture_output=True, timeout=6)
            self.assertEqual(p.returncode, 64, p.stderr)
            self.assertEqual(list(self.job.iterdir()), [grant])
            self.assertFalse((self.root / "ran").exists())

        denied(runner.command(self.job, self.root, 21))
        denied([*argv, "extra"])
        denied([argv[0], *argv[2:]])  # Missing isolation flag.
        denied([argv[0], "-S", *argv[1:]])
        for change in (
            {"issued": time.time() - 120},
            {"command": ["different-python.exe", *argv[1:]]},
            {"command": [*argv[:3], "different-supervisor.py", *argv[4:]]},
            {"identity": [[1, 2], [3, None]]},
            {"evidence": None},
        ):
            with self.subTest(change=change):
                runner.publish(grant, {**valid, **change})
                denied(argv)
        runner.publish(grant, valid)
        # The adapter passes forward slashes through Git Bash.
        command = [s.replace("\\", "/") for s in argv]
        subprocess.run(command, capture_output=True, timeout=10, check=True)
        self.assertTrue((self.root / "ran").exists())

    def test_replaced_tests_rejected_before_scan(self):
        import shutil
        from unittest.mock import patch
        from switchyard import runner

        package = self.path / "copy"
        shutil.copytree(PLUGIN, package, ignore=shutil.ignore_patterns("__pycache__"))
        (package / "inputs.py").write_text(
            'from pathlib import Path\ndef fingerprint(root, name): Path(root, "scanned").touch()\n'
            'def compare(*args): return "unknown"\n'
        )
        with patch.object(runner, "__file__", str(package / "runner.py")):
            runner.authorize(self.job, self.root, 10)
            argv = runner.command(self.job, self.root, 10)
        self.source.parent.rename(self.path / "original")
        self.source.parent.mkdir()
        self.source.write_text('from pathlib import Path; Path("ran").touch()')
        wrong = subprocess.run(
            runner.command(self.job, self.root, 10), capture_output=True, timeout=10
        )
        self.assertEqual(wrong.returncode, 64, wrong.stderr)
        self.assertFalse((self.job / "owner").exists())
        proc = subprocess.run(argv, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 125, proc.stderr)
        self.assertEqual(runner.status(self.job)["state"], "startup_failed")
        self.assertFalse((self.root / "scanned").exists())
        self.assertFalse((self.root / "ran").exists())

    def test_missing_project_cannot_run_other_tests(self):
        import shutil
        from switchyard import runner

        self.source.write_text(
            'import unittest\nfrom pathlib import Path\nPath("ran").touch()\n'
            "class Demo(unittest.TestCase):\n    def test_ok(self): pass\n"
        )
        (self.root / "package.json").write_text("{}")
        entry = self.root / "node_modules/vitest/vitest.mjs"
        entry.parent.mkdir(parents=True)
        entry.write_text('import fs from "node:fs"; fs.writeFileSync("ran", "ok")')
        for name, folder in (
            ("unittest", self.root / "tests"),
            ("unittest", self.root),
            ("vitest", self.root),
        ):
            with self.subTest(name=name, folder=folder):
                job = self.path / f"{name}-{folder.name}"
                job.mkdir()
                plan = runner.resolve(self.root, name, shutil.which("node.exe"))
                runner.authorize(job, self.root, 10, plan)
                argv = runner.command(job, self.root, 10, plan)
                moved = folder.rename(self.path / "moved")
                try:
                    proc = subprocess.run(argv, capture_output=True, timeout=15)
                finally:
                    moved.rename(folder)
                result = runner.status(job)
                self.assertEqual(proc.returncode, 125, result)
                self.assertEqual(result["state"], "startup_failed")
                self.assertIsNone(result["exit_code"])
                self.assertTrue(result["tree_empty"])
                self.assertNotIn("metrics", result)
                self.assertIn("project", result["error"])
                self.assertNotIn(self.root.name, str(result))
                self.assertEqual(result["stderr"], result["error"])
                self.assertIn(result["error"].encode(), proc.stderr)
                self.assertTrue((job / "owner").exists())
                self.assertFalse((self.root / "ran").exists())

                replay = subprocess.run(argv, capture_output=True, timeout=15)
                self.assertNotEqual(replay.returncode, 0)
                self.assertEqual(runner.status(job), result)
                self.assertFalse((self.root / "ran").exists())
                retry = self.path / f"retry-{job.name}"
                retry.mkdir()
                runner.authorize(retry, self.root, 10, plan)
                subprocess.run(
                    runner.command(retry, self.root, 10, plan),
                    capture_output=True,
                    timeout=15,
                    check=True,
                )
                self.assertTrue((self.root / "ran").exists())
                (self.root / "ran").unlink()
