"""Pressure freshness and CPT-only lifecycle checks; no hardware access."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from dataclasses import replace
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from PySide6.QtWidgets import QApplication
import app_core as core
import cpt_monitor as monitor


class CPTMonitorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_stale_pressure_is_not_displayed_as_current(self):
        cfg = core.ChannelConfig()
        latest = core.LatestPressure()
        latest.publish(core.PressureSample(1, 50, 100, 41.2))
        self.assertEqual(monitor.measurement(latest, cfg, 100.1)["pressure_mbar"], 41.2)
        self.assertIsNone(monitor.measurement(latest, cfg, 102)["pressure_mbar"])
        self.assertIsNone(monitor.measurement(latest, cfg, 99)["pressure_mbar"])

    def test_only_cpt_readers_open_and_close(self):
        readers = []
        class FakeReader:
            def __init__(self, cfg, latest, store, port):
                self.port = port
                self.stop_event = threading.Event()
                self.closed = False
                latest.publish(core.PressureSample(1, time.time(), time.monotonic(), 191 if cfg.index == 1 else 41))
                latest.set_status("Receiving")
                readers.append(self)
            def close(self):
                self.stop_event.set()
                self.closed = True
        with tempfile.TemporaryDirectory() as directory:
            store = monitor.MonitorLog(directory)
            sources = [{"cfg": replace(core.ChannelConfig(), index=i), "port": f"TEST{i}",
                        "latest": core.LatestPressure(), "reader": None} for i in (1, 2)]
            window = monitor.PressureWindow(sources, store, Path(directory)/"status.json")
            try:
                with patch.object(core, "CPTReader", FakeReader), \
                     patch.object(core, "Engine", side_effect=AssertionError("MFC Engine must not open")), \
                     patch.object(core, "SerialNEXTransport", side_effect=AssertionError("NEX must not open")):
                    window.show()
                    window.start_readers()
                    self.assertEqual([s["value_label"].text() for s in sources], ["191.0", "41.0"])
                    self.assertEqual([r.port for r in readers], ["TEST1", "TEST2"])
                    window.close()
                    deadline = time.monotonic()+2
                    while not window._closed and time.monotonic()<deadline:
                        self.app.processEvents()
                        time.sleep(.01)
                    self.assertTrue(window._closed)
                    self.assertTrue(all(r.closed for r in readers))
            finally:
                window.stop_readers()
                store.close()


if __name__ == "__main__":
    unittest.main()

