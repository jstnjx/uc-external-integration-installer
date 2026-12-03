import threading
import unittest
from dashboard_cache import Snapshot


class SnapshotTests(unittest.TestCase):
    def test_reads_during_slow_refresh_and_signal_during_collection(self):
        started = threading.Event()
        release = threading.Event()
        def collect():
            started.set()
            release.wait(5)
            return "new"
        slot = Snapshot(collect, 60, "old")
        worker = threading.Thread(target=slot.refresh_once)
        worker.start()
        self.assertTrue(started.wait(1))
        self.assertEqual(slot.read()[0], "old")
        ticket = slot.request()
        self.assertTrue(slot.read()[1]["refreshing"])
        release.set()
        worker.join(2)
        self.assertEqual(slot.read()[0], "new")
        self.assertLess(slot.read()[1]["completed"], ticket)
        slot.refresh_once()
        self.assertEqual(slot.read()[1]["completed"], ticket)

    def test_failure_retains_last_known_value(self):
        def fail():
            raise RuntimeError("sensitive exception")
        slot = Snapshot(fail, 60, {"old": True})
        ticket = slot.request()
        slot.refresh_once()
        value, meta = slot.read()
        self.assertEqual(value, {"old": True})
        self.assertEqual(meta["error"], "RuntimeError")
        self.assertEqual(meta["completed"], ticket)
        self.assertFalse(meta["refreshing"])
