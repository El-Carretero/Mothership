"""Recover logged Mono12 capacity failure without changing timing or precision."""
import copy
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dualcam.cameras import CameraError, MantaPair
from dualcam.config import default_config
from dualcam.engine import CaptureError, run_capture
from dualcam.storage import load_manifest, read_image, pixel_checksum
from hardware_simulator import simulated_hardware
from test_cameras import CONFIG, setup_sdk

LOGGED_MAX = 56.89576695493855


class FormatDependentRate:
    """One observed Mono12 point; Packed ceiling is deliberately hypothetical."""
    def __init__(self, cam, packed_max=67):
        self.cam, self.packed_max = cam, packed_max
        self.value = 30.
    def get_range(self):
        return .008381903179345562, LOGGED_MAX if str(self.cam.fmt) == 'Mono12' else self.packed_max
    def get(self):
        return self.value
    def set(self, value):
        if not self.get_range()[0] <= value <= self.get_range()[1]:
            raise ValueError('unsupported FPS')
        self.value = value


def install_capacity(cam, packed_max=67):
    rate = FormatDependentRate(cam, packed_max)
    cam.features['AcquisitionFrameRateAbs'] = rate
    cam.features['AcquisitionFrameRateLimit'] = type('Limit', (), {'get': lambda self: rate.get_range()[1]})()


class CaptureRecovery(unittest.TestCase):
    def test_legacy_mono12_settings_get_lossless_packing_at_same_fps(self):
        sdk, _, a, b = setup_sdk()
        for c in (a, b):
            install_capacity(c)
        config = [{**c, 'pixel_format': 'Mono12'} for c in CONFIG]
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(config, 60, 61) as pair:
                for info in pair.info['cameras'].values():
                    self.assertEqual(info['requested_pixel_format'], 'Mono12')
                    self.assertEqual(info['pixel_format'], 'Mono12Packed')
                    self.assertEqual(info['fps'], 60)
                    self.assertEqual(info['frame_count'], 61)
                    self.assertEqual(info['format_negotiation']['status'], 'applied')
                    self.assertEqual(info['format_negotiation']['initial_configuration']['fps_max_hz'], LOGGED_MAX)
        self.assertTrue(all(c['pixel_format'] == 'Mono12' for c in config))

    def test_policy_can_be_disabled(self):
        sdk, _, a, _ = setup_sdk()
        install_capacity(a)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaises(CameraError):
                with MantaPair([{**c, 'pixel_format': 'Mono12', 'auto_pack_12bit': False} for c in CONFIG], 60, 61):
                    pass
        self.assertEqual(a.fmt, 'Mono12')

    def test_no_fallback_to_mono8_when_packed_also_cannot_run(self):
        sdk, _, a, _ = setup_sdk()
        install_capacity(a, packed_max=50)
        pair = MantaPair([{**c, 'pixel_format': 'Mono12'} for c in CONFIG], 60, 61)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaises(CameraError):
                pair.__enter__()
        self.assertEqual(a.fmt, 'Mono12Packed')
        self.assertIsNone(a.handler)
        self.assertEqual(pair.info['cameras']['nomarski']['format_negotiation']['status'], 'failed')

    def test_communication_failure_never_triggers_format_retry(self):
        sdk, _, a, _ = setup_sdk()
        a.features['ExposureTimeAbs'].get_range = lambda: (_ for _ in ()).throw(RuntimeError('link failure'))
        pair = MantaPair([{**c, 'pixel_format': 'Mono12'} for c in CONFIG], 60, 61)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaises(CameraError):
                pair.__enter__()
        self.assertNotIn('format_negotiation', pair.info['cameras']['nomarski'])

    def test_native_pixels_capture_one_trigger_after_both_cameras_ready(self):
        with tempfile.TemporaryDirectory() as folder, simulated_hardware(real_time=True) as (cameras, device):
            for c in cameras:
                install_capacity(c)
            config = default_config()
            config['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            config.update(output_root=folder)
            config['cameras'] = [{**c, 'pixel_format': 'Mono12'} for c in CONFIG]
            config['acquisition'].update(fps=60, duration_s=.2, auto_analyze=False)
            events = []
            path = run_capture(config, events.append, threading.Event())
            data = load_manifest(path)
            self.assertEqual(data['status'], 'complete')
            self.assertEqual(device.commands.count('*TRG'), 1)
            self.assertEqual(len(data['shots']), 26)
            self.assertTrue(data['reference_sequence_validated'])
            self.assertEqual(len([e for e in events if e['type'] == 'camera_format']), 2)
            for row in data['shots']:
                c = cameras[0 if row['role'] == 'nomarski' else 1]
                pixels = read_image(path / row['raw_path'])
                self.assertEqual(pixel_checksum(pixels), c.expected_hashes[row['index']])
                self.assertEqual(row['pixel_format'], 'Mono12Packed')
                self.assertEqual(row['bit_depth'], 12)
                self.assertEqual(row['nominal_timing_fps_hz'], 60)

    def test_failed_packed_second_camera_still_never_fires_dg(self):
        with tempfile.TemporaryDirectory() as folder, simulated_hardware() as (cameras, device):
            install_capacity(cameras[0])
            install_capacity(cameras[1], packed_max=50)
            config = default_config()
            config['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            config['output_root'] = folder
            config['cameras'] = [{**c, 'pixel_format': 'Mono12'} for c in CONFIG]
            events = []
            with self.assertRaises(CaptureError) as caught:
                run_capture(config, events.append, threading.Event())
            self.assertEqual(device.shots, 0)
            data = json.loads((caught.exception.experiment_path / 'diagnostics.json').read_text())
            self.assertIsNone(data['dg_trigger'])
            self.assertTrue(any('밸브 구동 명령 없음' in e.get('message','') for e in events))


if __name__ == '__main__':
    unittest.main()
