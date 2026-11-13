import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import tempfile
import unittest
from pathlib import Path
import numpy as np
from PySide6.QtWidgets import QApplication, QDialog
from PySide6.QtCore import QTimer, QCoreApplication, QEvent
from dualcam.gui import MainWindow
from dualcam.config import default_config
from dualcam.storage import atomic_json


class ReviewGUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_repeated_zoom_and_details_do_not_retain_hidden_dialogs(self):
        with tempfile.TemporaryDirectory() as d:
            window = MainWindow(demo=True, settings_file=Path(d) / 'settings.json')
            window.show()
            pane = window.panes['nomarski']['raw']
            pane.set_array(np.zeros((50, 50), np.uint8))
            window.role_metadata['nomarski'] = {'density_status': 'test', 'warnings': []}
            try:
                for _ in range(10):
                    QTimer.singleShot(0, lambda: self.app.activeModalWidget().accept())
                    pane.mouseDoubleClickEvent(None)
                    QTimer.singleShot(0, lambda: self.app.activeModalWidget().accept())
                    window.show_analysis_details('nomarski')
                    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                    self.app.processEvents()
                self.assertEqual(window.findChildren(QDialog), [])
            finally:
                window.close()
                window.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_rediscovery_cannot_rebind_saved_serial_silently(self):
        with tempfile.TemporaryDirectory() as d:
            config = default_config()
            config['cameras'][0].update(id='a', serial='original-a')
            path = Path(d) / 'settings.json'
            atomic_json(path, config)
            window = MainWindow(demo=True, settings_file=path)
            try:
                window.on_event({'type': 'cameras', 'items': [{'id':'a', 'serial':'different-device'}]})
                self.assertEqual(window.collect_config()['cameras'][0]['serial'], 'original-a')
            finally:
                window.close()
                window.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


if __name__ == '__main__':
    unittest.main()
