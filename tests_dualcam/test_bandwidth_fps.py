"""Bandwidth-dependent FPS ranges; this fixture is not measured Manta firmware."""
import copy
import json
import threading
import unittest
from unittest.mock import patch

from dualcam.cameras import CameraError, MantaPair
from dualcam.engine import CaptureError, run_capture
from test_cameras import CONFIG, Feature, setup_sdk
from test_audit_regressions import fixture

LOGGED_MAX = 56.89576695493855


class CoupledRate:
    def __init__(self, camera, *, fixed=False, ceiling=67.0):
        self.camera, self.fixed, self.ceiling = camera, fixed, ceiling
        self.value = 30.0

    def get_range(self):
        bandwidth = self.camera.features['StreamBytesPerSecond'].get()
        high = LOGGED_MAX if self.fixed else min(self.ceiling, LOGGED_MAX * bandwidth / 45_000_000)
        return 0.008381903179345562, high

    def get(self):
        return self.value

    def set(self, value):
        lo, hi = self.get_range()
        if not lo <= value <= hi:
            raise ValueError('device rejected unavailable FPS')
        self.value = value


def coupled_sdk(*, fixed=False, bandwidth_max=124_000_000, ceiling=67.0):
    sdk, system, a, b = setup_sdk()
    for cam in (a, b):
        cam.features['StreamBytesPerSecond'].limits = (1_000_000, bandwidth_max)
        rate = CoupledRate(cam, fixed=fixed, ceiling=ceiling)
        cam.features['AcquisitionFrameRateAbs'] = rate
        cam.features['AcquisitionFrameRateLimit'] = type('Limit', (), {'get': lambda self, r=rate: r.get_range()[1]})()
        cam.features['StreamFrameRateConstrain'] = Feature(True)
        cam.features['GevSCPSPacketSize'] = Feature(8228, (576, 9000))
    return sdk, system, a, b


class BandwidthFPS(unittest.TestCase):
    def test_60_fps_can_be_restored_within_shared_budget(self):
        sdk, _, a, b = coupled_sdk()
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 60, 61) as pair:
                for info in pair.info['cameras'].values():
                    self.assertEqual(info['fps'], 60)
                    attempts = info['bandwidth_fps_attempts']
                    self.assertEqual(attempts[0]['fps_max_hz'], LOGGED_MAX)
                    self.assertEqual(attempts[-1]['stream_bytes_per_second'], 55_000_000)
                self.assertLessEqual(sum(i['stream_bytes_per_second'] for i in pair.info['cameras'].values()), 110_000_000)
        self.assertTrue(a.features['StreamFrameRateConstrain'].get())
        self.assertTrue(b.features['StreamFrameRateConstrain'].get())

    def test_sensor_limit_is_not_silently_clamped_or_bypassed(self):
        sdk, _, a, _ = coupled_sdk(fixed=True)
        pair = MantaPair(CONFIG, 60, 61)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, '56.895767') as caught:
                pair.__enter__()
        self.assertIn('nomarski', str(caught.exception))
        self.assertIn('Mono12Packed', str(caught.exception))
        self.assertIn('No DG trigger', str(caught.exception))
        self.assertEqual(a.features['AcquisitionFrameRateAbs'].get(), 30)
        info = pair.info['cameras']['nomarski']
        self.assertEqual(info['exposure_us'], 35)
        self.assertEqual(len(info['bandwidth_fps_attempts']), 2)
        self.assertIsNone(a.handler)

    def test_50_fps_works_without_increasing_bandwidth(self):
        sdk, _, _, _ = coupled_sdk(fixed=True)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 50, 51) as pair:
                self.assertTrue(all(i['stream_bytes_per_second'] == 45_000_000 for i in pair.info['cameras'].values()))

    def test_mono12_keeps_format_and_reports_packed_option(self):
        sdk, _, a, _ = coupled_sdk(fixed=True)
        config = [{**c, 'pixel_format': 'Mono12', 'auto_pack_12bit': False} for c in CONFIG]
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, 'Mono12Packed'):
                with MantaPair(config, 60, 61):
                    pass
        self.assertEqual(a.fmt, 'Mono12')
        self.assertEqual(a.features['StreamBytesPerSecond'].get(), 55_000_000)

    def test_hardware_bandwidth_ceiling_is_respected(self):
        sdk, _, _, _ = coupled_sdk(bandwidth_max=48_000_000)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 60, 61) as pair:
                self.assertTrue(all(i['stream_bytes_per_second'] == 48_000_000 for i in pair.info['cameras'].values()))

    def test_second_camera_limit_is_identified(self):
        sdk, _, a, b = coupled_sdk()
        b.features['AcquisitionFrameRateAbs'].fixed = True
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, 'mach_zehnder'):
                with MantaPair(CONFIG, 60, 61):
                    pass
        self.assertFalse(a.opened)
        self.assertFalse(b.opened)
        self.assertIsNone(a.handler)

    def test_reported_payload_is_used_for_transfer_estimate(self):
        sdk, _, a, b = coupled_sdk()
        for cam in (a, b):
            cam.features['PayloadSize'] = Feature(800_000)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 60, 61) as pair:
                for info in pair.info['cameras'].values():
                    self.assertEqual(info['payload_bytes'], 800_000)
                    self.assertEqual(info['required_payload_bytes_per_second'], 48_000_000)

    def test_device_rounding_cannot_exceed_the_shared_budget(self):
        sdk, _, a, _ = coupled_sdk()
        class RoundedBudget(Feature):
            def set(self, value):
                # Within generic numeric readback tolerance, but above the cap.
                self.value = value + 100 if value == 55_000_000 else value
        a.features['StreamBytesPerSecond'] = RoundedBudget(115_000_000, (1_000_000, 124_000_000))
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, 'shared-link budget'):
                with MantaPair(CONFIG, 60, 61):
                    pass

    def test_limit_read_error_is_not_used_as_permission_to_capture(self):
        sdk, _, a, _ = coupled_sdk()
        a.features['AcquisitionFrameRateLimit'].get = lambda: (_ for _ in ()).throw(RuntimeError('SDK read failed'))
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(RuntimeError, 'SDK read failed'):
                with MantaPair(CONFIG, 60, 61):
                    pass
        self.assertIsNone(a.handler)

    def test_failure_diagnostics_and_no_trigger_through_engine(self):
        helpers = fixture('test_engine').EngineTests()
        helpers.setUp()
        self.addCleanup(helpers.doCleanups)
        cfg, history, DG, _ = helpers._fake_hardware()
        cfg['acquisition'].update(mode='continuous', fps=60, duration_s=1, auto_analyze=False)
        cfg['cameras'] = copy.deepcopy(CONFIG)
        sdk, _, _, _ = coupled_sdk(fixed=True)
        with patch('dualcam.cameras._load_sdk', return_value=sdk), patch('dualcam.dg645.DG645', DG):
            with self.assertRaises(CaptureError) as caught:
                run_capture(cfg, lambda event: None, threading.Event())
        self.assertNotIn('fire', history)
        data = json.loads((caught.exception.experiment_path / 'diagnostics.json').read_text())
        self.assertIn('bandwidth_fps_attempts', json.dumps(data))


if __name__ == '__main__':
    unittest.main()
