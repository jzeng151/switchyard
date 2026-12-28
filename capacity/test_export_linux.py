"""Focused checks for the standalone, read-only Linux peer sample."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import export_linux

if sys.platform == "linux":
    import fcntl

SCRIPT = Path(__file__).resolve().with_name("export_linux.py")
MEM = b"MemFree: 99 kB\nMemAvailable: 123 kB\n"
FIRST = b"cpu  10 5 1 20 5 4 3 0 1 1\n"
SECOND = b"cpu  18 6 4 40 8 6 4 1 7 2\n"


@unittest.skipUnless(sys.platform == "linux", "requires Linux procfs")
class CounterTests(unittest.TestCase):
    def run_sample(self, *, mem=MEM, second=SECOND, cpus=4, platform="linux"):
        stats = iter((FIRST, second))

        def open_proc(path, mode):
            self.assertEqual(mode, "rb")
            if path == Path("/proc/stat"):
                data = next(stats)
            elif path == Path("/proc/meminfo"):
                data = mem
            else:
                self.fail(f"Unexpected read: {path}")
            if data is None:
                raise PermissionError("private detail")
            return io.BytesIO(data)

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(Path, "open", open_proc),
            patch.object(Path, "home", side_effect=RuntimeError("no home")),
            patch.object(sys, "argv", ["-"]),
            patch.object(sys, "platform", platform),
            patch.object(os, "cpu_count", return_value=cpus),
            patch.object(time, "sleep") as sleep,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = export_linux.main()
        if code:
            self.assertEqual(out.getvalue(), "")
            self.assertEqual(err.getvalue(), "Capacity unavailable.\n")
            return None
        self.assertEqual(err.getvalue(), "")
        sleep.assert_called_once_with(0.2)
        return json.loads(out.getvalue())

    def test_aggregate_excludes_guest_and_treats_iowait_as_idle(self):
        data = self.run_sample(second=SECOND + b"cpu0 0 0 0 0\n")
        self.assertEqual(data["available_ram_bytes"], 125952)
        self.assertEqual(data["cpu_percent"], 41.0)
        self.assertIsNone(data["heavy_busy"])

    def test_bad_counters_are_unknown_then_recover(self):
        for second in (
            None,
            FIRST,
            b"cpu0 18 6 4 40 8 6 4 1 7 2\n",
            b"cpu 18 6 0 40 8 6 4 1 7 2\n",
            b"cpu 18 6 4 40 8 6 4 bad 7 2\n",
            b"cpu 18 6 4 40 8 6 4 1 7 2",
            b"cpu 18 6 4 40 8 6 4 1 " + b"9" * 4096 + b" 2\n",
        ):
            with self.subTest(second=second and second[:32]):
                self.assertIsNone(self.run_sample(second=second)["cpu_percent"])
        idle = self.run_sample(second=b"cpu 10 5 1 21 5 4 3 0 1 1\n")
        self.assertEqual(idle["cpu_percent"], 0.0)
        self.assertEqual(self.run_sample()["cpu_percent"], 41.0)

    def test_zero_available_memory_is_not_a_failed_read(self):
        data = self.run_sample(mem=b"MemAvailable: 0 kB\n")
        self.assertIsNotNone(data)
        self.assertEqual(data["available_ram_bytes"], 0)

    def test_required_data_fails_closed_then_recovers(self):
        for mem in (
            None,
            b"MemFree: 42 kB\n",
            b"MemAvailable: -1 kB\n",
            b"MemAvailable: 4 MB\n",
            b"MemAvailable: 99999999999999999 kB\n",
            MEM + MEM,
            MEM + b" " * 65536 + b"\n",
        ):
            with self.subTest(mem=mem and mem[:40]):
                self.assertIsNone(self.run_sample(mem=mem))
        self.assertIsNone(self.run_sample(cpus=None))
        self.assertIsNone(self.run_sample(cpus=0))
        self.assertIsNone(self.run_sample(cpus=65537))
        with patch.object(time, "time", return_value=0):
            self.assertIsNone(self.run_sample())
        self.assertIsNone(self.run_sample(platform="win32"))
        self.assertEqual(self.run_sample()["available_ram_bytes"], 125952)


@unittest.skipUnless(sys.platform == "linux", "requires Linux procfs")
class StandaloneTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.lock = self.home / "agent-work" / "lock"

    def invoke(self, *args, stdin=False):
        return subprocess.run(
            [sys.executable, "-I", "-B", "-" if stdin else str(SCRIPT), *args],
            cwd=self.home,
            env={"HOME": str(self.home)},
            input=SCRIPT.read_bytes() if stdin else b"",
            capture_output=True,
            timeout=5,
        )

    def sample(self, *, stdin=False):
        before = int(time.time())
        result = self.invoke(stdin=stdin)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertLess(len(result.stdout), 512)
        self.assertRegex(result.stdout, rb"^\{[^\r\n]+\}\n\Z")
        data = json.loads(result.stdout.decode("utf-8"))
        self.assertEqual(
            data.keys(),
            {
                "version",
                "sampled_at_unix_s",
                "available_ram_bytes",
                "cpu_percent",
                "logical_cpus",
                "heavy_busy",
            },
        )
        self.assertIs(type(data["available_ram_bytes"]), int)
        self.assertGreaterEqual(data["available_ram_bytes"], 0)
        for key in ("version", "sampled_at_unix_s", "logical_cpus"):
            self.assertIs(type(data[key]), int)
            self.assertGreater(data[key], 0)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["logical_cpus"], os.cpu_count())
        self.assertLessEqual(before, data["sampled_at_unix_s"])
        self.assertLessEqual(data["sampled_at_unix_s"], int(time.time()))
        cpu = data["cpu_percent"]
        if cpu is not None:
            self.assertIs(type(cpu), float)
            self.assertTrue(0 <= cpu <= 100)
            self.assertEqual(cpu, round(cpu, 1))
        return data

    def test_file_and_stdin_without_wrapper(self):
        refused = self.invoke("private argument")
        self.assertNotEqual(refused.returncode, 0)
        self.assertEqual(refused.stdout, b"")
        self.assertEqual(refused.stderr, b"Capacity unavailable.\n")
        for stdin in (False, True):
            data = self.sample(stdin=stdin)
            self.assertIsNone(data["heavy_busy"])
            self.assertEqual(list(self.home.iterdir()), [])

    def test_real_flock_and_release(self):
        self.lock.parent.mkdir()
        with self.lock.open("xb") as holder:
            self.assertIs(self.sample()["heavy_busy"], False)
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIs(self.sample(stdin=True)["heavy_busy"], True)
        self.assertIs(self.sample()["heavy_busy"], False)

    def test_lock_identity_and_uncertain_views(self):
        self.lock.parent.mkdir()
        self.lock.touch()
        info = self.lock.stat()
        device = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}"
        row = f"1: FLOCK ADVISORY WRITE 42 {device}:{info.st_ino} 0 EOF\n".encode()

        def busy(view):
            def read(path, mode):
                self.assertEqual(path, Path("/proc/locks"))
                self.assertEqual(mode, "rb")
                if view is None:
                    raise PermissionError
                return io.BytesIO(view)

            with (
                patch.object(Path, "home", return_value=self.home),
                patch.object(Path, "open", read),
            ):
                return export_linux.heavy_busy()

        self.assertIs(busy(b""), False)
        # On Btrfs, /proc/locks can report the superblock's device while
        # stat reports a subvolume's device. Inode alone proves neither state.
        ambiguous = row.replace(device.encode(), b"ff:fffff")
        self.assertIsNone(busy(ambiguous))
        self.assertIs(busy(ambiguous + row), True)
        self.assertIs(busy(row + ambiguous), True)
        self.assertIs(busy(b""), False)
        self.assertIs(busy(row.replace(b" 0 EOF", b"0 0 EOF")), False)
        for view in (
            None,
            row.rstrip(),
            b"bad row\n",
            b" " * 1048576 + b"\n",
            row.replace(b"FLOCK", b"-> FLOCK"),
            row.replace(b"FLOCK", b"POSIX"),
            row.replace(b"WRITE", b"READ"),
        ):
            self.assertIsNone(busy(view))
        self.assertIs(busy(row + row.replace(b"FLOCK", b"-> FLOCK")), True)
        target = self.home / "moved"
        self.lock.rename(target)
        self.lock.symlink_to(target)
        self.assertIsNone(busy(b""))
        self.lock.unlink()
        self.lock.mkdir()
        self.assertIsNone(busy(b""))
