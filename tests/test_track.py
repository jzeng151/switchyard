"""Native, isolated terminal CLI tests; never consult a default profile."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TRACK = Path(__file__).resolve().parents[1] / "switchyard" / "track.py"
PYTHON = [sys.executable, "-I", "-B"]
RUN = ["run", "--kind", "test", "--"]
OBSERVE = """
import json, sys
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import direct
print(json.dumps(direct.observe(Path(sys.argv[2]), SimpleNamespace(check_read=lambda path: False))))
"""


@unittest.skipUnless(os.name == "nt", "Windows Job Objects")
class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve(
            strict=True
        )
        self.home = self.root / "private home"
        self.home.mkdir()
        self.data = self.home / "plugin-data" / "switchyard"
        self.env = dict(os.environ, HERMES_HOME=str(self.home))

    def cli(self, *args, code=0, inject=None, **kwargs):
        command = [*PYTHON, TRACK, *args]
        if inject:
            # Instrument only this isolated CLI process, not the actual workload.
            source = (
                "import runpy,sys; from pathlib import Path\n"
                "sys.argv.pop(0); sys.path.insert(0, str(Path(sys.argv[0]).parent))\n"
                + inject
                + "\nrunpy.run_path(sys.argv[0], run_name='__main__')"
            )
            command = [*PYTHON, "-c", source, TRACK, *args]
        result = subprocess.run(
            command,
            cwd=self.root,
            env=self.env,
            capture_output=True,
            timeout=15,
            **kwargs,
        )
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def rows(self):
        report = json.loads(
            subprocess.check_output(
                [*PYTHON, "-c", OBSERVE, TRACK.parent, self.data],
                cwd=self.root,
                env=self.env,
                timeout=10,
            )
        )
        self.assertEqual(report["status"], "ok")
        return report["rows"]

    def test_disabled_or_invalid_command_does_not_execute(self):
        touch = [*PYTHON, "-c", 'open("ran", "x").close()']
        self.cli(*RUN, *touch, code=125)
        self.assertEqual(list(self.home.iterdir()), [])
        self.cli("enable")
        for args in (
            [],
            ["status", "extra"],
            RUN,
            ["run", "--", *touch],
            ["run", "--kind", "test", *touch],
            ["run", "--kind", "private-argument", "--", *touch],
        ):
            with self.subTest(args=args):
                result = self.cli(*args, code=2)
                self.assertNotIn(b"private-argument", result.stderr)
        for suffix in (".CmD", ".bat"):
            batch = self.root / ("not-tracked" + suffix)
            batch.write_text("@echo BAD > ran\n")
            self.cli(*RUN, batch, code=2)
        self.assertFalse((self.root / "ran").exists())
        self.assertEqual(self.rows(), [])

    def test_real_path_command_inherits_streams_args_and_environment(self):
        self.cli("enable")
        exe = Path(sys.executable)
        self.env.update(PATH=str(exe.parent), SWITCHYARD_TEST="private-variable")
        source = r"""
import os, sys
assert os.environ["SWITCHYARD_TEST"] == "private-variable"
assert sys.argv[1:] == ['private-argument & "quoted"', "", "--kind", "--"]
sys.stdout.buffer.write(sys.stdin.buffer.read() + b"\x00\xffprivate-output")
sys.stderr.buffer.write(b"\xfeprivate-error")
open("once", "x").close()
sys.exit(23)
"""
        result = self.cli(
            *RUN,
            exe.name,
            "-I",
            "-B",
            "-c",
            source,
            'private-argument & "quoted"',
            "",
            "--kind",
            "--",
            input=b"a\r\nb",
            code=23,
        )
        self.assertEqual(result.stdout, b"a\r\nb\x00\xffprivate-output")
        self.assertEqual(result.stderr, b"\xfeprivate-error")
        self.assertTrue((self.root / "once").is_file())
        (row,) = self.rows()
        self.assertEqual(
            (row["source"], row["kind"], row["state"]), ("terminal", "test", "failed")
        )
        self.assertGreater(row["elapsed_seconds"], 0)
        self.assertGreaterEqual(row["total_processes"], 1)
        self.assertGreater(row["peak_commit_bytes"], 0)
        self.assertGreaterEqual(row["cpu_seconds"], 0)
        for path in self.data.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"private-", path.read_bytes())

    def test_full_windows_exit_code_survives_tracking(self):
        self.cli("enable")
        self.cli(
            *RUN,
            sys._base_executable,
            "-I",
            "-B",
            "-c",
            "import ctypes; ctypes.windll.kernel32.ExitProcess(0xABCDEF01)",
            code=0xABCDEF01,
        )

    def test_missing_counters_do_not_change_exit_or_result(self):
        self.cli("enable")
        inject = """
import native
def unavailable(tree):
    raise OSError("private detail")
native.accounting = unavailable
"""
        result = self.cli(
            *RUN, *PYTHON, "-c", "raise SystemExit(21)", inject=inject, code=21
        )
        self.assertEqual(result.stderr, b"")
        (row,) = self.rows()
        self.assertEqual(row["state"], "failed")
        self.assertIsNone(row["cpu_seconds"])

    def test_lost_drain_evidence_does_not_overwrite_root_exit(self):
        self.cli("enable")
        inject = """
import native
def unavailable(tree):
    raise OSError("private detail")
native.active = unavailable
"""
        result = self.cli(
            "run",
            "--kind",
            "build",
            "--",
            *PYTHON,
            "-c",
            "raise SystemExit(18)",
            inject=inject,
            code=18,
        )
        self.assertEqual(result.stderr, b"")
        (row,) = self.rows()
        self.assertEqual((row["kind"], row["state"]), ("build", "cleanup_unverified"))

    def test_startup_error_does_not_leak_or_block_next_launch(self):
        self.cli("enable")
        malformed = self.root / "private-file.exe"
        malformed.write_bytes(b"not a Windows program")
        result = self.cli(*RUN, malformed, "private-argument", code=125)
        self.assertNotIn(b"private-", result.stderr)
        self.cli(*RUN, *PYTHON, "-c", "pass")
        states = [row["state"] for row in self.rows()]
        self.assertNotIn("running", states)
        self.assertEqual(states.count("succeeded"), 1)

    def test_live_sample_and_output_before_stdin_release(self):
        self.cli("enable")
        out = self.root / "out"
        with (
            out.open("wb") as stream,
            subprocess.Popen(
                [
                    *PYTHON,
                    TRACK,
                    *RUN,
                    *PYTHON,
                    "-c",
                    'print("ready", flush=True); assert input() == "release"',
                ],
                stdin=subprocess.PIPE,
                stdout=stream,
                stderr=subprocess.PIPE,
                cwd=self.root,
                env=self.env,
            ) as proc,
        ):
            try:
                deadline = time.monotonic() + 8
                while (
                    not out.stat().st_size
                    and proc.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.025)
                self.assertEqual(out.read_bytes().strip(), b"ready")
                time.sleep(0.75)
                (row,) = self.rows()
                self.assertEqual(row["state"], "running")
                self.assertIsNone(row["finished_at_unix_s"])
                self.assertGreaterEqual(row["total_processes"], 1)
                self.assertGreater(row["elapsed_seconds"], 0.3)
                _, err = proc.communicate(b"release\n", timeout=6)
                self.assertEqual(proc.returncode, 0, err)
            finally:
                if proc.poll() is None:
                    proc.kill()
        (final,) = self.rows()
        self.assertEqual(final["state"], "succeeded")
        self.assertGreater(final["elapsed_seconds"], row["elapsed_seconds"])
        self.assertIsNotNone(final["finished_at_unix_s"])

    def test_root_exit_allows_brief_cleanup_but_bounds_lingering_tree(self):
        self.cli("enable")
        child = """
import time
held = open("held", "xb")
print("ready", flush=True)
time.sleep(.15)
open("cleaned", "x").close()
time.sleep(10)
"""
        root = """
import sys, subprocess
p = subprocess.Popen([sys.executable, "-I", "-B", "-c", sys.argv[1]], stdout=subprocess.PIPE)
assert p.stdout.readline().strip() == b"ready"
sys.exit(17)
"""
        started = time.monotonic()
        self.cli(*RUN, *PYTHON, "-c", root, child, code=17)
        self.assertLess(time.monotonic() - started, 8)
        (self.root / "held").unlink()  # Still-open Windows handles forbid deletion.
        self.assertTrue((self.root / "cleaned").is_file())
        (row,) = self.rows()
        self.assertEqual(row["state"], "failed")
        self.assertGreaterEqual(row["total_processes"], 2)

    def test_slow_store_does_not_extend_child_grace(self):
        self.cli("enable")
        inject = """
import direct, time
original = direct.Writer.sample
def slow(self, metrics):
    time.sleep(2)
    return original(self, metrics)
direct.Writer.sample = slow
"""
        child = """
from pathlib import Path
import time
print('ready', flush=True)
time.sleep(1.1)
Path('late').touch()
time.sleep(5)
"""
        root = """
import sys, subprocess
p = subprocess.Popen([sys.executable, '-I', '-B', '-c', sys.argv[1]], stdout=subprocess.PIPE)
assert p.stdout.readline().strip() == b'ready'
sys.exit(19)
"""
        self.cli(*RUN, *PYTHON, "-c", root, child, inject=inject, code=19)
        self.assertFalse((self.root / "late").exists())

    def test_interrupt_drains_the_job(self):
        self.cli("enable")
        # Raise Python's SIGINT in just the tracker, never the test runner's console.
        inject = """
import _thread, threading, time
def interrupt():
    while not Path("held").exists():
        time.sleep(.01)
    _thread.interrupt_main()
threading.Thread(target=interrupt, daemon=True).start()
"""
        result = self.cli(
            *RUN,
            *PYTHON,
            "-c",
            'import time; f=open("held", "xb"); time.sleep(10)',
            inject=inject,
            code=130,
        )
        self.assertEqual(result.stderr, b"")
        (self.root / "held").unlink()
        (row,) = self.rows()
        self.assertEqual(row["state"], "cancelled")

    def test_publication_failure_never_retries_or_masks_exit(self):
        self.cli("enable")
        inject = """
import direct
def fail(operation):
    def broken(*args, **kwargs):
        with open("calls", "a") as log:
            print(operation, file=log)
        raise OSError("private-detail")
    return broken
"""
        task = [
            *RUN,
            *PYTHON,
            "-c",
            'import time; open("once","x").close(); time.sleep(.8); raise SystemExit(19)',
        ]
        denied = self.cli(*task, inject=inject + 'direct.begin=fail("begin")', code=125)
        self.assertNotIn(b"private-detail", denied.stderr)
        self.assertFalse((self.root / "once").exists())
        inject += """
class Writer:
    sample = fail("sample")
    finish = fail("finish")
    close = fail("close")
direct.begin = lambda *a, **kw: Writer()
"""
        result = self.cli(*task, inject=inject, code=19)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        self.assertTrue((self.root / "once").is_file())
        self.assertEqual(
            (self.root / "calls").read_text().splitlines(),
            ["begin", "sample", "finish", "close"],
        )

    def test_consent_is_explicit_and_profile_local(self):
        self.assertEqual(json.loads(self.cli("status").stdout), {"enabled": False})
        self.assertEqual(list(self.home.iterdir()), [])
        self.cli("enable")
        self.assertTrue(self.data.is_dir())
        self.assertEqual(json.loads(self.cli("status").stdout), {"enabled": True})
        self.cli("disable")
        self.assertEqual(json.loads(self.cli("status").stdout), {"enabled": False})

    def test_missing_or_indirect_profile_never_creates_data(self):
        import _winapi

        link = self.root / "alias"
        _winapi.CreateJunction(str(self.home), str(link))
        self.addCleanup(link.rmdir)
        self.env.update(HOME=str(self.root), USERPROFILE=str(self.root))
        del self.env["HERMES_HOME"]
        self.cli("status", code=2)
        invalid = [
            self.home.name,
            self.root / "absent",
            self.home / ".." / self.home.name,
            link,
        ]
        short = Path(_winapi.GetShortPathName(str(self.home)))
        if short != self.home:
            invalid.append(short)
        for home in invalid:
            with self.subTest(home=home):
                self.env["HERMES_HOME"] = str(home)
                self.cli("enable", code=2)
        self.assertFalse((self.root / "absent").exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_redirected_profile_data_is_never_followed(self):
        import _winapi

        outside = self.root / "elsewhere"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(self.data.parent))
        self.addCleanup(self.data.parent.rmdir)
        self.cli("enable", code=2)
        self.assertEqual(list(outside.iterdir()), [])
