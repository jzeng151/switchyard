"""Exercise GPU sampling with a disposable module and synthetic Windows counters."""

import ctypes as c
import unittest
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as w
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import switchyard


class _Raw(c.Structure):
    _fields_ = [
        ("status", w.DWORD),
        ("time", w.FILETIME),
        ("first", c.c_longlong),
        ("second", c.c_longlong),
        ("multi", w.DWORD),
    ]


class _Item(c.Structure):
    _fields_ = [("name", c.c_void_p), ("raw", _Raw)]


def engine(pid, high=0, low=1, phys=0, index=0):
    return (
        f"pid_{pid}_luid_0x{high:08x}_0x{low:08x}_phys_{phys}"
        f"_eng_{index}_engtype_Compute_0"
    )


class Gpu(unittest.TestCase):
    def setUp(self):
        # Don't prime or consume the package's real shared baseline.
        source = Path(switchyard.__file__).with_name("gpu_windows.py")
        self.assertTrue(source.is_file(), "GPU sampler is missing")
        spec = spec_from_file_location("gpu_fixture", source)
        self.gpu = module_from_spec(spec)
        self.pdh = Mock()
        self.load = self.enterContext(patch.object(c, "WinDLL", return_value=self.pdh))
        spec.loader.exec_module(self.gpu)
        self.load.assert_not_called()
        self.clock = 10_000_000
        self.gpu.monotonic_ns = lambda: self.clock * 100
        self.rows = [(engine(1), 0)]
        self.pdh.PdhOpenQueryW.side_effect = self.open
        self.pdh.PdhAddEnglishCounterW.side_effect = self.add
        self.pdh.PdhCloseQuery.return_value = 0
        self.pdh.PdhCollectQueryData.return_value = 0
        self.pdh.PdhGetRawCounterValue.side_effect = self.kind
        self.pdh.PdhGetRawCounterArrayW.side_effect = self.array

    @staticmethod
    def open(source, user, query):
        query.value = 42
        return 0

    @staticmethod
    def add(query, path, user, counter):
        counter.value = 43
        return 0

    @staticmethod
    def kind(counter, kind, raw):
        kind.value = 0x20510500  # PERF_100NSEC_TIMER
        return 0

    def array(self, counter, size, count, items):
        # PDH owns neither the output buffer nor the strings embedded in it.
        names = [(row[0] + "\0").encode("utf-16-le") for row in self.rows]
        offset = len(names) * c.sizeof(_Item)
        need = offset + sum(map(len, names))
        count.value = len(names)
        if items is None or size.value < need:
            size.value = need
            return w.LONG(0x800007D2).value  # PDH_MORE_DATA
        base = c.addressof(items.contents)
        for i, (name, (_, ticks)) in enumerate(zip(names, self.rows)):
            record = _Item.from_address(base + i * c.sizeof(_Item))
            record.name = base + offset
            c.memmove(record.name, name, len(name))
            offset += len(name)
            record.raw = _Raw(status=i % 2, first=ticks, second=self.clock)
        return 0

    def read(self, step=10_000_000):
        self.clock += step
        return self.gpu.gpu_percent()

    def test_busiest_engine_groups_processes_only(self):
        busy = [
            (engine(1), 2_000_000),
            (engine(2), 3_016_000),
            (engine(3, high=1), 1_000_000),
            (engine(3, low=2), 2_500_000),
            (engine(3, phys=1), 3_300_000),
            (engine(3, index=1), 4_999_000),
        ]
        self.rows = [(name, 0) for name, _ in reversed(busy)]
        self.assertIsNone(self.read())
        self.rows = busy
        self.assertEqual(self.read(), 50.2)
        self.assertEqual(self.read(), 0.0)
        self.assertEqual(
            self.pdh.PdhAddEnglishCounterW.call_args.args[1],
            r"\GPU Engine(*)\Utilization Percentage",
        )
        self.assertEqual(self.pdh.PdhCloseQuery.call_count, 3)

    def test_rapid_reads_preserve_baseline_and_gaps_reprime(self):
        self.assertIsNone(self.read())
        self.rows = [(engine(1), 500_000)]
        self.assertIsNone(self.read(999_999))
        self.assertEqual(self.pdh.PdhCollectQueryData.call_count, 1)
        self.assertEqual(self.read(1), 50.0)
        self.assertEqual(self.read(300_000_000), 0.0)
        self.assertIsNone(self.read(300_000_001))
        self.rows = [(engine(1), 1_500_000)]
        self.assertEqual(self.read(), 10.0)

    def test_churn_is_not_idle_and_keeps_the_new_baseline(self):
        self.assertIsNone(self.read())
        self.rows.append((engine(2), 100))
        self.assertIsNone(self.read())
        self.rows.reverse()
        self.assertEqual(self.read(), 0.0)
        self.rows.pop()
        self.assertIsNone(self.read())
        self.rows = [(engine(2), 5_000_100)]
        self.assertEqual(self.read(), 50.0)

    def test_invalid_deltas_are_not_clamped_or_cancelled_out(self):
        self.rows = [(engine(1), -10), (engine(2), 0)]
        self.assertIsNone(self.read())
        self.rows = [(engine(1), -11), (engine(2), 1_000_000)]
        self.assertIsNone(self.read())  # one reset hides behind another's growth
        self.assertEqual(self.read(), 0.0)
        self.rows = [(engine(1), 5_000_000), (engine(2), 6_000_000)]
        self.assertIsNone(self.read())  # over 100% before rounding
        self.rows = [(engine(1), 10_000_000), (engine(2), 11_000_000)]
        self.assertEqual(self.read(), 100.0)

    def test_native_timer_drives_the_rate_and_rejects_stale_samples(self):
        now = 0
        self.gpu.monotonic_ns = lambda: now
        self.assertIsNone(self.read())
        now += 1_000_000_000
        self.rows = [(engine(1), 5_000_000)]
        self.assertEqual(self.read(20_000_000), 25.0)
        now += 1_000_000_000
        self.assertIsNone(self.read(300_000_001))
        now += 1_000_000_000
        self.assertIsNone(self.read(0))
        now += 1_000_000_000
        self.assertIsNone(self.read(999_999))
        now += 1_000_000_000
        self.rows = [(engine(1), 5_500_000)]
        self.assertEqual(self.read(1), 50.0)

    def test_missing_or_invalid_item_invalidates_the_whole_interval(self):
        valid = [(engine(1), 0), (engine(2), 0)]
        for i, rows in enumerate(([], valid + [("_Total", 0)], valid + [valid[0]])):
            with self.subTest(i=i):
                self.rows = rows
                self.assertIsNone(self.read())
                self.rows = valid
                self.assertIsNone(self.read())
                self.assertEqual(self.read(), 0.0)

    def test_corrupt_array_does_not_turn_into_a_measurement(self):
        self.rows.append((engine(2), 0))
        self.assertIsNone(self.read())

        def damaged(counter, size, count, items):
            status = self.array(counter, size, count, items)
            if not status:
                row = _Item.from_address(c.addressof(items.contents))
                corrupt(size, count, row)
            return status

        for i, corrupt in enumerate(
            (
                lambda s, n, r: setattr(r.raw, "status", 0xC0000BC6),
                lambda s, n, r: setattr(r.raw, "second", self.clock - 1),
                lambda s, n, r: setattr(r, "name", 1),
                lambda s, n, r: setattr(n, "value", 0xFFFFFFFF),
                lambda s, n, r: setattr(s, "value", s.value + 2),
                lambda s, n, r: setattr(s, "value", s.value - 2),
            )
        ):
            with self.subTest(i=i):
                self.pdh.PdhGetRawCounterArrayW.side_effect = damaged
                self.assertIsNone(self.read())
                self.pdh.PdhGetRawCounterArrayW.side_effect = self.array
                self.assertIsNone(self.read())
                self.assertEqual(self.read(), 0.0)

    def test_provider_errors_close_queries_and_recover(self):
        self.assertIsNone(self.read())
        for function, failure, closes in (
            ("PdhOpenQueryW", [0], 0),  # success but no handle
            ("PdhAddEnglishCounterW", [0], 1),
            ("PdhAddEnglishCounterW", [-1], 1),
            ("PdhCollectQueryData", OSError("private"), 1),
            ("PdhGetRawCounterValue", [0], 1),  # unsupported counter type
            ("PdhGetRawCounterArrayW", [-1], 1),
            ("PdhCloseQuery", [-1], 1),
        ):
            with self.subTest(function=function, failure=failure):
                before = self.pdh.PdhCloseQuery.call_count
                fn = getattr(self.pdh, function)
                original, fn.side_effect = fn.side_effect, failure
                try:
                    self.assertIsNone(self.read())
                finally:
                    fn.side_effect = original
                self.assertEqual(self.pdh.PdhCloseQuery.call_count, before + closes)
                self.assertIsNone(self.read())
                self.assertEqual(self.read(), 0.0)

    def test_bounded_resize_and_retry(self):
        self.assertIsNone(self.read())
        retries = 1

        def resize(counter, size, count, items):
            nonlocal retries
            if items and retries:
                retries -= 1
                size.value = 0  # not reliable on a nonzero-buffer retry
                return w.LONG(0x800007D2).value
            return self.array(counter, size, count, items)

        self.pdh.PdhGetRawCounterArrayW.side_effect = resize
        self.assertEqual(self.read(), 0.0)
        retries = 10
        self.assertIsNone(self.read())
        self.assertGreaterEqual(retries, 7)
        self.assertEqual(self.pdh.PdhCloseQuery.call_count, 3)

        def oversized(counter, size, count, items):
            size.value = 0xFFFFFFFF
            return w.LONG(0x800007D2).value

        self.pdh.PdhGetRawCounterArrayW.side_effect = oversized
        with patch.object(c, "create_string_buffer") as allocate:
            self.assertIsNone(self.read())
            allocate.assert_not_called()

    def test_overlapping_call_skips_without_stealing_the_interval(self):
        self.assertIsNone(self.read())
        self.rows = [(engine(1), 2_000_000)]
        entered, release = Event(), Event()

        def collect(query):
            if not entered.is_set():
                entered.set()
                if not release.wait(3):
                    raise TimeoutError
            return 0

        self.pdh.PdhCollectQueryData.side_effect = collect
        with ThreadPoolExecutor(1) as worker:
            active = worker.submit(self.read)
            try:
                self.assertTrue(entered.wait(3))
                self.assertIsNone(self.gpu.gpu_percent())
            finally:
                release.set()
            self.assertEqual(active.result(), 20.0)
        self.assertEqual(self.pdh.PdhCloseQuery.call_count, 2)

    def test_retired_read_does_not_seed_the_reloaded_module(self):
        def reload_during_close(query):
            self.gpu.__spec__.loader.exec_module(self.gpu)
            self.gpu.monotonic_ns = lambda: self.clock * 100
            return 0

        self.pdh.PdhCloseQuery.side_effect = reload_during_close
        self.assertIsNone(self.read())
        self.pdh.PdhCloseQuery.side_effect = None
        self.assertIsNone(self.read())
        self.assertEqual(self.read(), 0.0)
        self.assertEqual(self.pdh.PdhCloseQuery.call_count, 3)

    def test_unsupported_is_lazy_and_unavailable(self):
        self.load.side_effect = OSError("unavailable")
        self.assertIsNone(self.gpu.gpu_percent())
        self.load.assert_called_once_with("pdh.dll", winmode=0x800)
