"""Adversarial review cases: real SDK pixels, delayed ACK, state retention."""
import json
import tempfile
import threading
import time
import unittest
import numpy as np
from pathlib import Path
from unittest.mock import patch

from dualcam.cameras import CameraError, MantaPair
from dualcam.config import default_config
from dualcam.engine import run_capture, CaptureError
from dualcam.storage import load_manifest, read_image, pixel_checksum
from test_cameras import CONFIG, Feature, EnumFeature, FakeFrame, setup_sdk
from hardware_simulator import simulated_hardware


class Review104(unittest.TestCase):
    def test_received_pixels_must_match_configured_format_and_size(self):
        for frame in (FakeFrame(array=[[100]]), FakeFrame(fmt='Mono12')):
            sdk, _, a, _ = setup_sdk()
            with patch('dualcam.cameras._load_sdk', return_value=sdk):
                with MantaPair(CONFIG, 60, 2) as pair:
                    pair.arm()
                    a.emit(frame)
                    with self.assertRaisesRegex(CameraError, 'differs from configured'):
                        pair.check_errors()

    def test_complete_queued_frames_survive_a_later_bad_frame(self):
        sdk, _, a, _ = setup_sdk()
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 60, 3) as pair:
                pair.arm()
                a.emit(FakeFrame(frame_id=1, timestamp=100))
                a.emit(FakeFrame(frame_id=2, timestamp=200))
                a.emit(FakeFrame(frame_id=3, timestamp=300, status='Incomplete'))
                pair.stop()
                frames = list(pair.drain_pending())
                self.assertEqual([f['frame_id'] for f in frames], [1, 2])
                self.assertEqual(list(pair.drain_pending()), [])
                with self.assertRaises(CameraError):
                    pair.check_errors()

    def test_two_aliases_cannot_select_one_physical_camera(self):
        sdk, _, a, b = setup_sdk()
        b.get_serial = a.get_serial
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with self.assertRaisesRegex(CameraError, 'same physical camera'):
                with MantaPair(CONFIG, 60, 2):
                    pass

    def test_all_lut_banks_are_disabled(self):
        sdk, _, a, b = setup_sdk()
        banks = {}
        for cam in (a, b):
            cam.features['LUTSelector'] = EnumFeature('LUT2', choices=['LUT1', 'LUT2'])
            values = {'LUT1': True, 'LUT2': True}
            banks[cam.camera_id] = values
            class SelectedEnable:
                def __init__(self, camera, states):
                    self.camera, self.states = camera, states
                def get(self):
                    return self.states[self.camera.features['LUTSelector'].get()]
                def set(self, value):
                    self.states[self.camera.features['LUTSelector'].get()] = value
            cam.features['LUTEnable'] = SelectedEnable(cam, values)
        with patch('dualcam.cameras._load_sdk', return_value=sdk):
            with MantaPair(CONFIG, 60, 2):
                self.assertTrue(all(not enabled for values in banks.values() for enabled in values.values()))

    def test_long_trigger_ack_does_not_block_frame_storage(self):
        # At 60 Hz x 2, the old 128-item queue fills in ~1.07 seconds.
        # Only the ACK is late; delivery of the trigger is successful exactly once.
        with tempfile.TemporaryDirectory() as d:
            cfg = default_config()
            cfg['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            cfg.update(backend='hardware', output_root=d)
            cfg['acquisition'].update(duration_s=1.4, auto_analyze=False)
            for camera, ident in zip(cfg['cameras'], ('a', 'b')):
                camera['id'] = ident
            with simulated_hardware(real_time=True) as (cameras, instrument):
                original = instrument.command
                delayed = False
                def command(cmd):
                    nonlocal delayed
                    if cmd == '*OPC?' and instrument.shots and not delayed:
                        delayed = True
                        time.sleep(1.65)
                    return original(cmd)
                instrument.command = command
                path = run_capture(cfg, lambda e: None, threading.Event())
                self.assertEqual(instrument.shots, 1)
                self.assertEqual(instrument.commands.count('*TRG'), 1)
            manifest = load_manifest(path)
            self.assertEqual(manifest['status'], 'complete')
            self.assertEqual(len(manifest['shots']), 170)
            for row in manifest['shots']:
                cam = cameras[0 if row['role'] == 'nomarski' else 1]
                self.assertEqual(pixel_checksum(read_image(path / row['raw_path'])),
                                 cam.expected_hashes[row['index']])


if __name__ == '__main__':
    unittest.main()
