"""Offscreen GUI verification; no SDK, network or instruments are accessed."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QFontDatabase
from PySide6.QtCore import QCoreApplication, QEvent

from dualcam.config import default_config
from dualcam.gui import MainWindow
from dualcam.storage import atomic_json


class TestGUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # Qt's Windows offscreen plugin has no native font database; explicitly
        # load installed system fonts for screenshot QA. Normal Windows UI uses
        # its native font database and needs no application font installation.
        if not QFontDatabase.families():
            font_root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
            for filename in ("segoeui.ttf", "segoeuib.ttf", "malgun.ttf", "malgunbd.ttf"):
                if (font_root / filename).is_file():
                    QFontDatabase.addApplicationFont(str(font_root / filename))

    @classmethod
    def tearDownClass(cls):
        # Finish Qt's native object destruction while Python/SDK libraries are
        # still alive. A QApplication left to interpreter teardown makes the
        # Linux offscreen fixture sensitive to native-library unload order.
        cls.app.closeAllWindows()
        for widget in cls.app.topLevelWidgets():
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        cls.app.processEvents()

    def wait_worker(self, window, timeout=90):
        deadline = time.monotonic() + timeout
        while window.worker is not None:
            self.app.processEvents()
            if time.monotonic() > deadline:
                window.stop()
                if window.worker is not None:
                    window.worker.wait(10000)
                self.fail("GUI worker timed out")
            time.sleep(.005)
        self.app.processEvents()

    def test_manual_zero_carrier_and_fractional_ranges_roundtrip(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = default_config()
            config["analysis"]["mach_zehnder"].update(carrier_x=0.0, carrier_y=0.07, pixel_size_um=2.5)
            settings = root / "settings.json"
            atomic_json(settings, config)
            window = MainWindow(demo=True, settings_file=settings, output=root / "data")
            try:
                fields = window.analysis_fields["mach_zehnder"]
                self.assertEqual(fields["carrier_x"].value(), 0)
                self.assertEqual(fields["path_length_mm"].minimum(), .0001)
                self.assertEqual(fields["filter_radius"].minimum(), .001)
                self.assertEqual(window.duration.minimum(), .001)
                collected = window.collect_config()["analysis"]["mach_zehnder"]
                self.assertEqual(collected["carrier_x"], 0)
                self.assertEqual(collected["pixel_size_um"], 2.5)
            finally:
                window.close()

    def test_worker_capture_analyze_browse_reopen_and_unavailable_density(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            window = MainWindow(demo=True, settings_file=root / "settings.json", output=root / "data")
            window.show()
            self.app.processEvents()
            dialogs = []
            with patch("dualcam.gui.QMessageBox.warning", side_effect=lambda *args: dialogs.append(str(args[-1]))):
                try:
                    window.auto_analyze.setChecked(False)
                    window.fps.setValue(10)
                    window.duration.setValue(.3)
                    window.start_capture()
                    self.wait_worker(window)
                    self.assertEqual(dialogs, [])
                    self.assertEqual(window.manifest["status"], "complete")
                    self.assertEqual(window.indices, [0, 1, 2, 3])
                    self.assertTrue(window.analyze_button.isEnabled())
                    self.assertEqual(window.shot_number.value(), 1)
                    window.start_analysis()
                    self.wait_worker(window)
                    self.assertEqual(dialogs, [])
                    self.assertEqual(window.manifest["analysis_status"], "complete")
                    window.slider.setValue(1)
                    self.app.processEvents()
                    for role in ("nomarski", "mach_zehnder"):
                        for pane in window.panes[role].values():
                            self.assertIsNotNone(pane.original)
                            self.assertFalse(pane.original.isNull())
                        self.assertTrue(window.metadata_buttons[role].isEnabled())
                        self.assertTrue(window.role_metadata[role]["warnings"])
                    # External screenshot checkpoint used by release visual QA.
                    screenshot = Path(__file__).resolve().parents[2] / "qa_ui.png"
                    self.assertTrue(window.grab().save(str(screenshot)))
                    experiment = window.experiment
                    window.close()

                    reopened = MainWindow(demo=True, settings_file=root / "reopened_settings.json", output=root / "data")
                    try:
                        reopened.open_experiment(experiment)
                        reopened.shot_number.setValue(2)
                        self.app.processEvents()
                        self.assertEqual(reopened.slider.value(), 2)
                        self.assertIsNotNone(reopened.panes["mach_zehnder"]["phase_png"].original)
                        fields = reopened.analysis_fields["nomarski"]
                        fields["nomarski_mode"].setCurrentIndex(fields["nomarski_mode"].findData("differential_only"))
                        reopened.start_analysis()
                        self.wait_worker(reopened)
                        self.assertEqual(dialogs, [])
                        self.assertEqual(reopened.role_metadata["nomarski"]["density_status"], "unavailable_differential_only")
                        self.assertIn("밀도 미산출", reopened.role_info["nomarski"].text())
                        self.assertIsNotNone(reopened.panes["nomarski"]["density_png"].original)
                        reopened.slider.setValue(0)
                        self.assertFalse(reopened.metadata_buttons["nomarski"].isEnabled())
                    finally:
                        reopened.close()
                finally:
                    if window.worker is not None:
                        window.stop()
                        self.wait_worker(window)
                    window.close()


if __name__ == "__main__":
    unittest.main()
