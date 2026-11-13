"""Fault injection across the real acquisition supervisor's cleanup boundaries."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dualcam.engine import run_capture, CaptureError
from dualcam.storage import load_manifest, Experiment
from test_audit_regressions import fixture


class CaptureFaults(unittest.TestCase):
    def setUp(self):
        self.helpers = fixture('test_engine').EngineTests()
        self.helpers.setUp()
        self.addCleanup(self.helpers.doCleanups)
        self.events = []
        self.cancel = self.helpers.cancel

    def test_cancel_during_final_readback_prevents_trigger(self):
        cfg, history, BaseDG, pair = self.helpers._fake_hardware()
        cancel = self.cancel
        class DG(BaseDG):
            def fire_once(self, before_trigger=None):
                # Represents the network readback work between the earlier
                # cancellation check and the actual master-trigger command.
                history.append('final_readback')
                cancel.set()
                return super().fire_once(before_trigger=before_trigger)
        with patch('dualcam.dg645.DG645', DG), patch('dualcam.cameras.MantaPair', pair):
            path = run_capture(cfg, self.events.append, self.cancel)
        self.assertNotIn('fire', history)
        self.assertNotIn('wait_idle', history)
        self.assertIn('camera_close', history)
        self.assertIn('dg_close', history)
        self.assertEqual(load_manifest(path)['status'], 'cancelled')

    def test_pretrigger_frame_during_final_readback_prevents_trigger(self):
        cfg, history, DG, BasePair = self.helpers._fake_hardware()
        class Pair(BasePair):
            def verify_waiting_for_trigger(self):
                raise CaptureError('unexpected frame before trigger')
        with patch('dualcam.dg645.DG645', DG), patch('dualcam.cameras.MantaPair', Pair):
            with self.assertRaises(CaptureError) as caught:
                run_capture(cfg, self.events.append, self.cancel)
        self.assertNotIn('fire', history)
        self.assertNotIn('wait_idle', history)
        diag = json.loads((caught.exception.experiment_path / 'diagnostics.json').read_text())
        self.assertIn('unexpected frame', diag['error'])
        self.assertIn('verify_waiting_for_trigger', diag['traceback'])

    def test_actual_exposure_guard_before_arming(self):
        cfg, history, DG, BasePair = self.helpers._fake_hardware(actual_fps=30)
        class Pair(BasePair):
            def __enter__(self):
                for info in self.info['cameras'].values():
                    info['exposure_us'] = 6000.0
                return super().__enter__()
        with patch('dualcam.dg645.DG645', DG), patch('dualcam.cameras.MantaPair', Pair):
            with self.assertRaisesRegex(CaptureError, 'exposure readback'):
                run_capture(cfg, self.events.append, self.cancel)
        self.assertNotIn('fire', history)
        self.assertNotIn('arm', history)

    def test_disk_failure_preserves_exception_path_and_runs_cleanup(self):
        cfg, history, DG, pair = self.helpers._fake_hardware()
        original = Experiment.record_event
        def broken_error_logging(experiment, event):
            if event['type'] == 'capture_error':
                raise OSError('disk full during error journal')
            return original(experiment, event)
        with patch('dualcam.dg645.DG645', DG), patch('dualcam.cameras.MantaPair', pair), \
             patch.object(Experiment, 'save_frame', side_effect=OSError('disk full during TIFF')), \
             patch.object(Experiment, 'record_event', broken_error_logging):
            with self.assertRaisesRegex(CaptureError, 'disk full during TIFF') as caught:
                run_capture(cfg, self.events.append, self.cancel)
        self.assertIsNotNone(caught.exception.experiment_path)
        self.assertEqual(history.count('fire'), 1)
        self.assertIn('camera_close', history)
        self.assertIn('wait_idle', history)
        self.assertIn('dg_close', history)
        self.assertEqual(load_manifest(caught.exception.experiment_path)['status'], 'failed')

    def test_prepare_failure_retains_sdk_context_and_sends_no_trigger(self):
        cfg, history, DG, BasePair = self.helpers._fake_hardware()
        class Pair(BasePair):
            def __enter__(self):
                self.info = {'configuration_error': 'selector failure',
                             'cameras': {'nomarski': {'configuration_stage': 'acquisition_start_gate'}}}
                raise RuntimeError('selector failure')
        with patch('dualcam.dg645.DG645', DG), patch('dualcam.cameras.MantaPair', Pair):
            with self.assertRaises(CaptureError) as caught:
                run_capture(cfg, self.events.append, self.cancel)
        self.assertNotIn('fire', history)
        manifest = load_manifest(caught.exception.experiment_path)
        self.assertEqual(manifest['camera_info']['cameras']['nomarski']['configuration_stage'], 'acquisition_start_gate')
        self.assertTrue((caught.exception.experiment_path / 'diagnostics.json').is_file())


if __name__ == '__main__':
    unittest.main()
