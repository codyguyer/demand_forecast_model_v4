"""Unit tests for the ``--verify`` guard helpers in the shared Smart View refresh driver.

The driver imports win32com/pywinauto at module import, so the module is loaded
from its file path and the tests are skipped where those packages are absent.
Only the pure helper (``_wait_numeric_count``) and the verify ladder wiring are
exercised -- no Excel is started.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path
from types import SimpleNamespace

DRIVER = Path(__file__).resolve().parents[1] / "data" / "raw" / "essbase" / "refresh_essbase_workbook.py"


def _load_driver():
    spec = importlib.util.spec_from_file_location("refresh_essbase_workbook", DRIVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


try:
    import pywinauto  # noqa: F401
    import win32com.client  # noqa: F401

    HAVE_COM = True
except Exception:  # noqa: BLE001
    HAVE_COM = False


@unittest.skipUnless(HAVE_COM, "win32com / pywinauto not available")
class TestWaitNumericCount(unittest.TestCase):
    def setUp(self) -> None:
        self.drv = _load_driver()

    def _clock(self):
        state = {"t": 0.0}

        def clock():
            return state["t"]

        def sleep(s):
            state["t"] += s

        return clock, sleep

    def test_passes_as_soon_as_count_reaches_minimum(self) -> None:
        counts = iter([0, 0, 3, 3])
        clock, sleep = self._clock()
        ok, n = self.drv._wait_numeric_count(lambda: next(counts), 1, settle_seconds=30, poll_seconds=5, sleep_fn=sleep, clock=clock)
        self.assertTrue(ok)
        self.assertEqual(n, 3)
        self.assertLess(clock(), 30)  # exited early, did not burn the full window

    def test_fails_after_settle_window_when_count_stays_zero(self) -> None:
        clock, sleep = self._clock()
        ok, n = self.drv._wait_numeric_count(lambda: 0, 1, settle_seconds=30, poll_seconds=5, sleep_fn=sleep, clock=clock)
        self.assertFalse(ok)
        self.assertEqual(n, 0)
        self.assertGreaterEqual(clock(), 30)

    def test_zero_min_always_passes(self) -> None:
        clock, sleep = self._clock()
        ok, _ = self.drv._wait_numeric_count(lambda: 0, 0, settle_seconds=30, poll_seconds=5, sleep_fn=sleep, clock=clock)
        self.assertTrue(ok)


@unittest.skipUnless(HAVE_COM, "win32com / pywinauto not available")
class TestVerifySheetLadder(unittest.TestCase):
    def setUp(self) -> None:
        self.drv = _load_driver()
        self.args = SimpleNamespace(verify_min_numeric=1, verify_settle_seconds=0, verify_poll_seconds=0, verify_retries=1)
        self.ws = SimpleNamespace(Name="Essbase_raw_data_qty")

    def test_re_refreshes_once_then_raises(self) -> None:
        calls = {"refresh": 0}
        self.drv._numeric_count = lambda excel, ws: 0
        self.drv._refresh_one_sheet = lambda excel, ws, hwnd, args: calls.__setitem__("refresh", calls["refresh"] + 1)
        with self.assertRaises(RuntimeError) as ctx:
            self.drv._verify_sheet(object(), self.ws, 0, self.args)
        self.assertEqual(calls["refresh"], 1)
        self.assertIn("silently no-oped", str(ctx.exception))
        self.assertIn("NOT saved", str(ctx.exception))

    def test_recovers_when_re_refresh_fills_the_grid(self) -> None:
        counts = iter([0, 5])
        calls = {"refresh": 0}
        self.drv._numeric_count = lambda excel, ws: next(counts)
        self.drv._refresh_one_sheet = lambda excel, ws, hwnd, args: calls.__setitem__("refresh", calls["refresh"] + 1)
        self.drv._verify_sheet(object(), self.ws, 0, self.args)  # no raise
        self.assertEqual(calls["refresh"], 1)

    def test_passes_first_time_without_re_refresh(self) -> None:
        calls = {"refresh": 0}
        self.drv._numeric_count = lambda excel, ws: 12
        self.drv._refresh_one_sheet = lambda excel, ws, hwnd, args: calls.__setitem__("refresh", calls["refresh"] + 1)
        self.drv._verify_sheet(object(), self.ws, 0, self.args)
        self.assertEqual(calls["refresh"], 0)


if __name__ == "__main__":
    unittest.main()
