import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QCoreApplication, QEvent
from dualcam.config import default_config
from dualcam.gui import MainWindow
from dualcam.storage import atomic_json
from hardware_simulator import simulated_hardware
from test_capture_recovery_v106 import install_capacity
import test_gui


class GUI106(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        cls.app.closeAllWindows()
        for w in cls.app.topLevelWidgets():
            w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        cls.app.processEvents()

    def test_existing_settings_capture_and_display_actual_packed_format(self):
        with tempfile.TemporaryDirectory() as folder, simulated_hardware() as (cameras, dg):
            config = default_config()
            config['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            config['output_root'] = folder
            config['acquisition'].update(duration_s=.2, auto_analyze=False)
            for cam, c, identity in zip(cameras, config['cameras'], ('a','b')):
                install_capacity(cam)
                c.update(id=identity, pixel_format='Mono12')
                c.pop('auto_pack_12bit')  # Old saved settings get the new default.
            settings = Path(folder)/'settings.json'
            atomic_json(settings, config)
            window = MainWindow(settings_file=settings)
            errors = []
            try:
                self.assertEqual(dg.shots, 0)
                with patch('dualcam.gui.QMessageBox.warning', side_effect=lambda *args: errors.append(args[-1])):
                    window.capture_button.click()
                    test_gui.TestGUI.wait_worker(self, window)
                self.assertEqual(errors, [])
                self.assertEqual(window.manifest['status'], 'complete')
                from dualcam import __version__
                self.assertEqual(window.manifest['app_version'], __version__)
                self.assertIn('v' + __version__, window.windowTitle())
                self.assertEqual(dg.shots, 1)
                self.assertEqual(len(window.manifest['shots']), 26)
                for fields in window.camera_fields.values():
                    self.assertEqual(fields['pixel_format'].currentData(), 'Mono12Packed')
                self.assertIn('DG *TRG 1회', window.logs.toPlainText())
            finally:
                window.close()

    def test_output_button_is_explicit_and_bypasses_camera_validation(self):
        with tempfile.TemporaryDirectory() as folder, simulated_hardware() as (_, device):
            config = default_config()
            config['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            config['output_root'] = folder
            settings = Path(folder)/'settings.json'
            atomic_json(settings, config)
            window = MainWindow(settings_file=settings)
            errors = []
            try:
                self.assertEqual(device.shots, 0)
                with patch('dualcam.cameras._load_sdk', side_effect=AssertionError('no cameras')), \
                     patch('dualcam.gui.QMessageBox.warning', side_effect=lambda *args: errors.append(args[-1])):
                    window.dg_test_button.click()
                    test_gui.TestGUI.wait_worker(self, window)
                self.assertEqual(errors, [])
                self.assertEqual(device.shots, 1)
                self.assertTrue(list((Path(folder)/'DG_diagnostics').glob('*.json')))
                self.assertIsNone(window.manifest)
            finally:
                window.close()
