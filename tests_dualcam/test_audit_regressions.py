"""Failure cases added by the v1.0.3 independent audit (no equipment)."""
import copy
import importlib.util
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from dualcam.cameras import CameraError, MantaPair, _number
from dualcam.engine import CaptureError, _validate_frame


def fixture(filename):
    spec = importlib.util.spec_from_file_location('audit_' + filename, Path(__file__).with_name(filename + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AuditRegressions(unittest.TestCase):
    def test_retained_glitch_filter_cannot_block_the_default_pulse(self):
        m = fixture('test_cameras')
        sdk, _, a, b = m.setup_sdk()
        for camera in (a, b):
            camera.features['SyncInSelector'] = m.EnumFeature('SyncIn2', choices=['SyncIn1', 'SyncIn2'])
            camera.features['SyncInGlitchFilter'] = m.Feature(50000, (0, 50000))
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(m.CONFIG, 60, 5) as pair:
                for camera in (a, b):
                    self.assertEqual(camera.features['SyncInSelector'].get(), 'SyncIn1')
                    self.assertEqual(camera.features['SyncInGlitchFilter'].get(), 0)

    def test_explicit_serial_binding_rejects_swapped_camera(self):
        m = fixture('test_cameras')
        sdk, *_ = m.setup_sdk()
        config = copy.deepcopy(m.CONFIG)
        config[0]['serial'] = 'serial-b'
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, 'serial mismatch'):
                with MantaPair(config, 60, 2):
                    pass

    def test_quantized_fps_maximum_is_handled_consistently(self):
        m = fixture('test_cameras')
        numeric = fixture('test_camera_numeric_compat')
        sdk, _, a, b = m.setup_sdk()
        for camera in (a, b):
            node = numeric.QuantizedRate(59.99880002399952)
            node.get_range = lambda: (1.0, 59.99880002399952)
            camera.features['AcquisitionFrameRateAbs'] = node
            camera.features['AcquisitionFrameRateLimit'].value = 59.99880002399952
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(m.CONFIG, 60, 5) as pair:
                self.assertAlmostEqual(pair.info['cameras']['nomarski']['fps'], 59.99880002399952)

    def test_frame_count_must_not_be_rounded_to_another_count(self):
        m = fixture('test_cameras')
        sdk, _, a, _ = m.setup_sdk()
        a.features['AcquisitionFrameCount'].get_increment = lambda: 2
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair(m.CONFIG, 60, 2):
                    pass

    def test_prepare_capture_only_cannot_change_acquisition_start_gate(self):
        m = fixture('test_cameras')
        sdk, _, a, _ = m.setup_sdk()
        original = a.prepare_capture_only
        def start(handler, buffer_count):
            original(handler, buffer_count)
            a.triggers['AcquisitionStart']['TriggerMode'] = 'Off'
        a.prepare_capture_only = start
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(m.CONFIG, 60, 2) as pair:
                with self.assertRaises(CameraError):
                    pair.arm()

    def test_fractional_frame_id_is_not_silently_truncated(self):
        frame = dict(role='nomarski', index=0, frame_id=12.5, status='Complete',
                     image=np.zeros((8, 8), np.uint16), pixel_format='Mono12', bit_depth=12)
        with self.assertRaises(CaptureError):
            _validate_frame(frame, dict(nomarski=0), dict(nomarski=None), 2)

    def test_empty_sensor_array_is_a_capture_error(self):
        frame = dict(role='nomarski', index=0, frame_id=12, status='Complete',
                     image=np.zeros((0, 8), np.uint8), pixel_format='Mono8', bit_depth=8)
        with self.assertRaises(CaptureError):
            _validate_frame(frame, dict(nomarski=0), dict(nomarski=None), 2)

    def test_final_trigger_guard_can_veto_without_sending(self):
        m = fixture('test_dg645')
        with m.simulator() as (dg, instrument):
            dg.connect()
            dg.configure({})
            def veto():
                raise CameraError('cancel or camera failure during DG verification')
            with self.assertRaisesRegex(CameraError, 'during DG verification'):
                dg.fire_once(before_trigger=veto)
            self.assertEqual(instrument.shots, 0)
            self.assertIsNone(dg.last_trigger)


if __name__ == '__main__':
    unittest.main()
