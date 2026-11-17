"""No physical hardware is used by these integration regressions."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import csv
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication, QMessageBox
from PySide6.QtCore import QCoreApplication, QEvent, QTimer, QThread
from PySide6.QtGui import QFontDatabase
import app_core as core
from dualcam.config import default_config
from dualcam.storage import load_manifest
from integrated.session import capture_with_telemetry, CaptureJournal
from integrated.window import MainWindow


class CombinedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        if not QFontDatabase.families():
            for name in ("segoeui.ttf", "malgun.ttf", "malgunbd.ttf"):
                path = Path("C:/Windows/Fonts") / name
                if path.exists(): QFontDatabase.addApplicationFont(str(path))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.configs = [replace(c, enabled=True, cpt_port=f"DEMO-CPT{c.index}", nex_port="DEMO-NEX")
                        for c in core.load_configs(self.root / "settings.json")]
        self.engine = core.Engine(self.configs, self.root / "mfc", demo=True)
        self.window = None

    def tearDown(self):
        if self.window:
            self.window.close()
            self.wait(lambda: not self.window.isVisible() and self.engine.closed.is_set(), 25)
            self.window.pressure.finish_shutdown()
            self.window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        if not self.engine.closed.is_set(): self.engine.shutdown(25)
        self.app.processEvents()
        self.temp.cleanup()

    def wait(self, predicate, seconds=10):
        end = time.monotonic() + seconds
        while not predicate():
            self.app.processEvents()
            if time.monotonic() >= end: self.fail("Timed out waiting for integration condition")
            time.sleep(.01)
        self.app.processEvents()

    def ready(self):
        self.engine.request("connect", 1).result(3)
        self.wait(lambda: self.engine.snapshot().get(1, {}).get("state") == "IDLE")

    def make_window(self):
        self.window = MainWindow(self.engine, settings_file=self.root / "camera.json", output=self.root / "experiments")
        self.window.show(); self.app.processEvents()
        return self.window

    def config(self):
        c = default_config(); c.update(backend="demo", output_root=str(self.root / "experiments"))
        c["acquisition"].update(mode="single", auto_analyze=False)
        return c

    def test_no_automatic_connection_or_output_at_startup(self):
        window = self.make_window()
        self.wait(lambda: bool(self.engine.snapshot()))
        self.assertTrue(all(v["state"] == "OFFLINE" for v in self.engine.snapshot().values()))
        self.assertFalse(window.acquisition.backend.isEnabled())
        self.assertEqual(window.acquisition.collect_config()["backend"], "demo")

    def test_demo_cannot_switch_to_hardware_after_worker(self):
        window = self.make_window()
        window.acquisition.set_busy(True); window.acquisition.set_busy(False)
        self.assertFalse(window.acquisition.backend.isEnabled())
        with self.assertRaises(ValueError):
            capture_with_telemetry({"backend": "hardware"}, lambda e: None, threading.Event(), self.engine)

    def test_capture_records_pressure_flow_and_database_identity(self):
        self.ready()
        path = capture_with_telemetry(self.config(), lambda e: None, threading.Event(), self.engine)
        manifest = load_manifest(path)
        self.assertEqual(manifest["status"], "complete")
        self.assertTrue(manifest["reference_sequence_validated"])
        link = json.loads((path / "pressure_flow_link.json").read_text())
        self.assertEqual(link["status"], "complete")
        self.assertEqual(Path(link["session_database"]), self.engine.store.db_path.resolve())
        with (path / "pressure_flow.csv").open(encoding="utf-8-sig", newline="") as f: rows = list(csv.DictReader(f))
        self.assertTrue(any(r["channel"] == "1" and r["pressure"] != "" for r in rows))
        self.assertEqual(self.engine.snapshot()[1]["state"], "IDLE")

    def test_capture_failure_preserves_sidecar_and_original_exception(self):
        path = self.root / "failed"; path.mkdir()
        def fail(config, emit, cancel):
            emit({"type": "experiment", "path": str(path)})
            raise RuntimeError("simulated camera failure")
        with self.assertRaisesRegex(RuntimeError, "simulated camera failure"):
            capture_with_telemetry(self.config(), lambda e: None, threading.Event(), self.engine, capture=fail)
        link = json.loads((path / "pressure_flow_link.json").read_text())
        self.assertEqual(link["status"], "failed")
        self.assertIn("simulated camera failure", link["workflow_error"])

    def test_telemetry_disk_error_is_reported(self):
        path = self.root / "disk_error"; path.mkdir()
        def fake(config, emit, cancel):
            emit({"type": "experiment", "path": str(path)})
            emit({"type": "done", "stage": "capture", "status": "complete"})
            return path
        events = []
        with patch.object(CaptureJournal, "close", side_effect=OSError("disk full")):
            # Use a closed stub to avoid leaking the real journal thread.
            with patch("integrated.session.CaptureJournal") as factory:
                factory.return_value.close.side_effect = OSError("disk full")
                factory.return_value.path = path
                with self.assertRaisesRegex(OSError, "disk full"):
                    capture_with_telemetry(self.config(), events.append, threading.Event(), self.engine, capture=fake)
        self.assertTrue(any(e.get("type") == "log" for e in events))

    def test_stop_all_invalidates_queued_start(self):
        self.ready(); window = self.make_window()
        window.pressure.manual.setText("150")
        window.pressure.apply(start=True)
        window.stop_all()
        self.wait(lambda: not window.pressure.pending)
        time.sleep(.2); self.app.processEvents()
        self.assertNotEqual(self.engine.snapshot()[1]["state"], "RUNNING")
        self.assertFalse(self.engine.plant.channels[1]["on"])

    def test_journal_failure_cancels_capture_before_workflow_finishes(self):
        path = self.root / "journal_failure"; path.mkdir()
        original = CaptureJournal.sample
        events = []
        cancel = threading.Event()
        def fail_in_worker(journal):
            if threading.current_thread().name == "Capture pressure journal":
                raise OSError("injected CSV failure")
            return original(journal)
        def capture(config, emit, cancel):
            emit({"type": "experiment", "path": str(path)})
            self.assertTrue(cancel.wait(2), "Capture must see the journal failure while still running")
            emit({"type": "done", "stage": "capture", "status": "cancelled"})
            return path
        with patch.object(CaptureJournal, "sample", fail_in_worker):
            with self.assertRaisesRegex(OSError, "injected CSV failure"):
                capture_with_telemetry(self.config(), events.append, cancel, self.engine, capture=capture)
        link = json.loads((path / "pressure_flow_link.json").read_text())
        self.assertEqual(link["status"], "telemetry_failed")
        self.assertIn("injected CSV failure", link["telemetry_error"])
        self.assertTrue(any("촬영 중단" in e.get("message", "") for e in events))

    def test_camera_error_is_preserved_when_journal_also_fails(self):
        path = self.root / "two_failures"; path.mkdir()
        original = CaptureJournal.sample
        def fail_in_worker(journal):
            if threading.current_thread().name == "Capture pressure journal":
                raise OSError("CSV failure")
            return original(journal)
        def capture(config, emit, cancel):
            emit({"type": "experiment", "path": str(path)})
            self.assertTrue(cancel.wait(2))
            raise RuntimeError("camera failure")
        with patch.object(CaptureJournal, "sample", fail_in_worker):
            with self.assertRaisesRegex(RuntimeError, "camera failure"):
                capture_with_telemetry(self.config(), lambda e: None, threading.Event(), self.engine, capture=capture)
        link = json.loads((path / "pressure_flow_link.json").read_text())
        self.assertEqual(link["status"], "telemetry_failed")
        self.assertEqual(link["workflow_error"], "camera failure")

    def test_capture_and_running_flow_share_one_window_and_stop(self):
        self.ready(); window = self.make_window()
        window.pressure.manual.setText("100"); window.pressure.apply(start=True)
        self.wait(lambda: self.engine.snapshot()[1]["state"] == "RUNNING")
        acq = window.acquisition
        acq.mode.setCurrentIndex(acq.mode.findData("single")); acq.auto_analyze.setChecked(True)
        acq.start_capture(); self.wait(lambda: acq.worker is None, 40)
        self.assertEqual(acq.manifest["status"], "complete")
        self.assertEqual(acq.manifest["analysis_status"], "complete")
        self.assertEqual(self.engine.snapshot()[1]["state"], "RUNNING")
        self.assertTrue((acq.experiment / "pressure_flow.csv").is_file())
        window.stop_all()
        self.wait(lambda: self.engine.snapshot()[1]["state"] == "IDLE")
        self.assertTrue(self.engine.snapshot()[1]["stop_confirmed"])

    def test_close_during_capture_waits_for_camera_and_mfc(self):
        self.ready(); window = self.make_window()
        acq = window.acquisition
        acq.auto_analyze.setChecked(False); acq.duration.setValue(2)
        acq.start_capture(); window.close()
        self.wait(lambda: self.engine.closed.is_set() and not window.isVisible(), 30)
        self.assertIsNone(acq.worker)
        self.assertEqual(self.engine.close_error, "")
        self.assertFalse(self.engine.plant.channels[1]["on"])

    def test_settings_and_map_dialogs_open(self):
        window = self.make_window()
        self.wait(lambda: bool(self.engine.snapshot()))
        window.pressure.settings(); window.pressure.show_map()
        self.app.processEvents()
        self.assertEqual(len(window.pressure.dialogs), 2)

    def test_demo_fault_selection_matches_engine(self):
        window = self.make_window()
        values = {window.pressure.fault.itemText(i) for i in range(1, window.pressure.fault.count())}
        self.assertEqual(values, {"pressure loss", "MFC timeout", "bad reply", "high pressure"})

    def test_worker_error_notification_does_not_block_event_processing(self):
        window = self.make_window()
        from dualcam import gui
        seen_threads = []
        original = gui.show_warning
        def show(*args):
            seen_threads.append(QThread.currentThread())
            return original(*args)
        def dismiss():
            for widget in QApplication.topLevelWidgets():
                if isinstance(widget, QMessageBox): widget.accept()
        rescue = QTimer(window); rescue.setSingleShot(True); rescue.timeout.connect(dismiss)
        rescue.start(1500)
        def fail(emit, cancel): raise OSError("injected worker failure")
        try:
            with patch.object(gui, "show_warning", show):
                window.acquisition.start_worker(fail, "error test")
                time.sleep(.1)
                started = time.monotonic(); self.app.processEvents()
                self.assertLess(time.monotonic() - started, .5)
                self.wait(lambda: window.acquisition.worker is None)
            boxes = [w for w in QApplication.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible()]
            self.assertTrue(any("injected worker failure" in w.text() for w in boxes))
            self.assertTrue(all(not w.isModal() for w in boxes))
            self.assertEqual(seen_threads, [window.thread()])
            window.stop_all()
        finally:
            rescue.stop(); dismiss()

    def test_busy_plot_export_does_not_block_gui_or_stop(self):
        window = self.make_window()
        entered, release = threading.Event(), threading.Event()
        def hold_plot():
            with core.PLOT_LOCK:
                entered.set(); release.wait(3)
        holder = threading.Thread(target=hold_plot); holder.start()
        try:
            self.assertTrue(entered.wait(1))
            window.pressure.last_plot = 0
            started = time.monotonic()
            window.pressure.poll(); window.pressure.canvas.draw()
            self.assertLess(time.monotonic() - started, .5)
            self.engine.request("stop_all").result(1)
            self.assertFalse(release.is_set())
        finally:
            release.set(); holder.join(2)
        self.wait(lambda: window.pressure.last_plot > 0)

    def test_shutdown_warning_returns_without_nested_event_loop(self):
        window = self.make_window()
        self.engine.shutdown(5)
        self.engine.close_error = "injected unconfirmed stop report"
        window.closing = True; window.shutdown_requested = True
        started = time.monotonic(); window.finish_close()
        self.assertLess(time.monotonic() - started, .5)
        boxes = [w for w in QApplication.topLevelWidgets() if isinstance(w, QMessageBox) and w.isVisible()]
        self.assertTrue(any("unconfirmed stop" in w.text() for w in boxes))
        for box in boxes: box.accept()
        self.wait(lambda: not window.isVisible())


if __name__ == "__main__": unittest.main()
