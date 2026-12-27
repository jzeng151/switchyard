"""Advisory matching across real, independently launched Windows jobs."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from switchyard import duplicates, inputs, runner


class Duplicates(unittest.TestCase):
    def setUp(self):
        scratch = Path(os.environ["HERMES_HOME"]) / "cache/scratch"
        scratch.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=scratch, prefix="yard overlap ")
        self.addCleanup(temp.cleanup)
        self.jobs = Path(temp.name) / "jobs"
        self.root = Path(temp.name) / "test project"
        (self.root / "tests").mkdir(parents=True)
        self.source = self.root / "tests/test_wait.py"
        self.source.write_text(
            "import time, unittest\nfrom pathlib import Path\n"
            "class Demo(unittest.TestCase):\n"
            "    def test_wait(self):\n"
            "        Path('ready').touch()\n"
            "        while not Path('finish').exists(): time.sleep(.03)\n"
        )
        self.plan = runner.resolve(self.root)

    def start(self, session="here", seconds=30):
        job = self.jobs / uuid.uuid4().hex
        job.mkdir(parents=True)
        runner.publish(job / "session.json", {"session": session, "key": "shared"})
        runner.authorize(job, self.root, seconds, self.plan)
        ready = self.root / "ready"
        ready.unlink(missing_ok=True)
        proc = subprocess.Popen(
            runner.command(job, self.root, seconds, self.plan),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.addCleanup(self.reap, job, proc)
        deadline = time.monotonic() + 8
        while not ready.exists():
            if proc.poll() is not None:
                self.fail(proc.communicate())
            if time.monotonic() >= deadline:
                self.fail(runner.status(job))
            time.sleep(0.025)
        self.assertEqual(runner.status(job)["state"], "running")
        return job, proc

    def reap(self, job, proc):
        if proc.poll() is None:
            (job / "cancel").touch()
        try:
            proc.communicate(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate(timeout=5)
            raise

    def find(self, session="here", seconds=30, plan=None, identity=None):
        return duplicates.find(
            self.jobs,
            session,
            self.root,
            seconds,
            plan or self.plan,
            identity or runner.worktree_identity(self.root, self.plan.name),
        ).matches

    def test_overlap_is_scoped_to_session_and_running_lease(self):
        first, proc = self.start()
        other, _ = self.start("elsewhere")
        self.assertEqual(self.find(), [first.name])
        second, _ = self.start()
        jobs = [first, second, other, first]
        self.assertEqual(self.find(), sorted([first.name, second.name]))
        self.assertEqual(
            duplicates.groups(jobs),
            {first.name: [second.name], second.name: [first.name]},
        )
        (first / "cancel").touch()
        self.assertEqual(duplicates.groups(jobs), {})
        self.assertEqual(self.find(), [second.name])
        self.assertEqual(proc.wait(timeout=8), 130)
        self.assertEqual(self.find(), [second.name])
        self.assertEqual(self.find("elsewhere"), [other.name])

    def test_only_equal_source_and_settings_match(self):
        first, _ = self.start()
        self.assertEqual(self.find(), [first.name])
        self.assertEqual(self.find(seconds=31), [])
        self.assertEqual(self.find(identity=[[1, 2], [3, 4]]), [])
        altered = runner.Recipe("unittest", (*self.plan.argv, "-v"))
        self.assertEqual(self.find(plan=altered), [])
        self.source.write_text(self.source.read_text() + "# new bytes\n")
        self.assertEqual(self.find(), [])
        second, _ = self.start()
        self.assertEqual(self.find(), [second.name])
        self.assertEqual(duplicates.groups([first, second]), {})

    def test_lost_supervisor_cannot_match_on_stale_marker(self):
        first, proc = self.start()
        second, _ = self.start()
        proc.kill()
        # The Windows venv launcher can exit before the supervisor drops its lease.
        proc.communicate(timeout=8)
        self.assertTrue((first / "match.json").exists())
        self.assertEqual(runner.status(first)["state"], "cleanup_unverified")
        self.assertEqual(self.find(), [second.name])
        self.assertEqual(duplicates.groups([first, second]), {})

    def test_stop_during_scan_is_not_a_match(self):
        first, _ = self.start()
        fingerprint = inputs.fingerprint

        def scan(root, name):
            (first / "cancel").touch()
            return fingerprint(root, name)

        with patch.object(inputs, "fingerprint", side_effect=scan):
            self.assertEqual(self.find(), [])
        self.assertTrue((first / "cancel").exists())

    def test_no_scan_for_panel_or_unrelated_requests(self):
        first, _ = self.start()
        second, _ = self.start()
        self.source.write_text("# changed after both launches")
        with patch.object(inputs, "fingerprint", wraps=inputs.fingerprint) as scan:
            self.assertEqual(
                duplicates.groups([first, second])[first.name], [second.name]
            )
            self.assertEqual(self.find(session="elsewhere"), [])
            self.assertEqual(self.find(seconds=31), [])
            scan.assert_not_called()
            self.assertEqual(self.find(), [])
            scan.assert_called_once_with(self.root, "unittest")

    def test_unknown_samples_never_match_each_other(self):
        large = self.root / "tests/large.py"
        with large.open("wb") as f:
            f.truncate(32_000_001)
        first, _ = self.start()
        second, _ = self.start()
        self.assertEqual(self.find(), [])
        self.assertEqual(duplicates.groups([first, second]), {})
        large.unlink()
        self.assertEqual(self.find(), [])

    def test_changed_node_entry_outside_sample_disqualifies_match(self):
        (self.root / "package.json").write_text("{}")
        cli = self.root / "node_modules/vitest/vitest.mjs"
        cli.parent.mkdir(parents=True)
        cli.write_text(
            "import fs from 'node:fs'; fs.writeFileSync('ready', '');"
            "setInterval(() => {}, 1000)"
        )
        node = shutil.which("node.exe")
        self.plan = runner.resolve(self.root, "vitest", node)
        first, _ = self.start()
        self.assertEqual(self.find(), [first.name])
        cli.write_text(cli.read_text() + "; // different CLI")
        self.plan = runner.resolve(self.root, "vitest", node)
        self.assertEqual(self.find(), [])
        second, _ = self.start()
        self.assertEqual(self.find(), [second.name])
        self.assertEqual(duplicates.groups([first, second]), {})

    def test_missing_or_inconsistent_records_are_not_launch_evidence(self):
        first, _ = self.start()
        second, _ = self.start()
        grant = json.loads((first / "grant.json").read_text())
        for name, replacement in [
            ("grant.json", None),
            ("grant.json", {**grant, "issued": None}),
            ("grant.json", json.loads((second / "grant.json").read_text())),
            ("session.json", {"session": "elsewhere"}),
            ("session.json", []),
            ("match.json", {"start_fingerprint": "bad"}),
        ]:
            with self.subTest(name=name, replacement=replacement):
                path = first / name
                old = path.read_bytes()
                try:
                    if replacement is None:
                        path.unlink()
                    else:
                        runner.publish(path, replacement)
                    self.assertEqual(self.find(), [second.name])
                    self.assertEqual(self.find("elsewhere"), [])
                    self.assertEqual(duplicates.groups([first, second]), {})
                finally:
                    path.write_bytes(old)
        self.assertEqual(self.find(), sorted([first.name, second.name]))

    def test_live_sample_is_the_start_not_the_end(self):
        job, proc = self.start()
        marker = job / "match.json"
        self.assertTrue(marker.is_file(), "launched job has no match evidence")
        sample = json.loads(marker.read_text())["start_fingerprint"]
        self.source.write_text("# replaced")
        (self.root / "finish").touch()
        self.assertEqual(proc.wait(timeout=8), 0)
        result = runner.status(job)
        self.assertEqual(result["inputs"], "changed")
        self.assertEqual(sample, result["start_fingerprint"])
        self.assertFalse(marker.exists())

    def test_recent_approval_is_a_separate_hint_before_any_launch_sample(self):
        job = self.jobs / uuid.uuid4().hex
        job.mkdir(parents=True)
        runner.publish(job / "session.json", {"session": "here", "key": "shared"})

        def hints(session="here", seconds=30):
            return duplicates.find(
                self.jobs,
                session,
                self.root,
                seconds,
                self.plan,
                runner.worktree_identity(self.root),
            )

        self.assertEqual(hints().recent, [])  # No approval yet.
        runner.authorize(job, self.root, 30, self.plan)
        self.source.write_text("# edited while starting")
        with patch.object(inputs, "fingerprint") as scan:
            self.assertEqual(hints().recent, [job.name])
            self.assertEqual(hints().matches, [])
            self.assertEqual(hints("other").recent, [])
            self.assertEqual(hints(seconds=31).recent, [])
            scan.assert_not_called()
        with patch.object(time, "time", return_value=time.time() + 61):
            self.assertEqual(hints().recent, [])
        grant_path = job / "grant.json"
        grant = json.loads(grant_path.read_bytes())
        runner.publish(grant_path, {**grant, "issued": 10**400})
        self.assertEqual(hints().recent, [])
        runner.publish(grant_path, grant)
        self.assertEqual(hints().recent, [job.name])
        for name in ("cancel", "result.json", "live.json", "owner"):
            (job / name).touch()
            self.assertEqual(hints().recent, [], name)
            (job / name).unlink()

    def test_recent_results_include_older_submission_finishing_last(self):
        from switchyard import panel

        # One anchor for every explicit mtime: the relative order is then fixed
        # even if a slow write delays a later iteration past an earlier offset.
        anchor = time.time()
        for i in range(23):
            job = self.jobs / f"{i:032x}"
            job.mkdir(parents=True)
            runner.publish(job / "session.json", {"session": "here"})
            runner.publish(job / "grant.json", {})
            runner.publish(
                job / "result.json", {"state": None if i == 21 else "succeeded"}
            )
            modified = anchor - (-1 if i == 21 else i)
            os.utime(job / "result.json", (modified, modified))
        page = panel.page(self.jobs, "here")
        self.assertTrue(page["limited"])
        self.assertEqual(
            [j["job_id"] for j in page["jobs"]], [f"{i:032x}" for i in range(20)]
        )
