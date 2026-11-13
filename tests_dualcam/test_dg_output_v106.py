"""Explicit DG test uses real loopback TCP, without cameras or physical output."""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dualcam.config import default_config
from dualcam.dg645 import DG645TriggerUncertain
from dualcam.dg_test import run_dg_output_test
from test_tcp_loopback import tcp_instrument


class DGOutputTest(unittest.TestCase):
    def test_one_explicit_cycle_over_tcp_without_camera(self):
        with tempfile.TemporaryDirectory() as folder, tcp_instrument() as (client, device):
            config = default_config()
            config['output_root'] = folder
            config['dg'].update(host=client.host, port=client.port)
            with patch('dualcam.cameras._load_sdk', side_effect=AssertionError('must not access cameras')):
                path = run_dg_output_test(config, lambda e: None, threading.Event())
            data = json.loads(path.read_text())
            self.assertEqual(data['status'], 'instrument_cycle_completed')
            self.assertFalse(data['physical_valve_motion_verified'])
            self.assertEqual(device.shots, 1)
            self.assertEqual(device.delays[2], (0, .05))
            self.assertEqual(device.delays[3], (0, .15))
            self.assertEqual(device.delays[4], (0, 0.))
            self.assertEqual(device.delays[6], (0, 0.))

    def test_cancel_during_dg_setup_sends_no_trigger(self):
        with tempfile.TemporaryDirectory() as folder, tcp_instrument() as (client, device):
            cancel = threading.Event()
            config = default_config()
            config['output_root'] = folder
            config['dg'].update(host=client.host, port=client.port)
            original = device.command
            def command(cmd):
                if cmd == 'DLAY 9,0,0.000000000000':
                    cancel.set()
                return original(cmd)
            device.command = command
            path = run_dg_output_test(config, lambda e: None, cancel)
            self.assertEqual(device.shots, 0)
            self.assertEqual(json.loads(path.read_text())['status'], 'cancelled_before_trigger')

    def test_uncertain_trigger_is_never_repeated(self):
        with tempfile.TemporaryDirectory() as folder, tcp_instrument(disconnect=True) as (client, device):
            config = default_config()
            config['output_root'] = folder
            config['dg'].update(host=client.host, port=client.port)
            with self.assertRaises(DG645TriggerUncertain):
                run_dg_output_test(config, lambda e: None, threading.Event())
            self.assertEqual(device.shots, 1)
            path = next((Path(folder) / 'DG_diagnostics').glob('*.json'))
            self.assertEqual(json.loads(path.read_text())['status'], 'uncertain_after_trigger')

    def test_demo_never_connects(self):
        config = default_config()
        config['backend'] = 'demo'
        with patch('dualcam.dg_test.DG645', side_effect=AssertionError('must not connect')):
            self.assertIsNone(run_dg_output_test(config, lambda e: None, threading.Event()))

    def test_presend_disk_failure_prevents_connection(self):
        with tempfile.TemporaryDirectory() as folder:
            config = default_config()
            config['output_root'] = folder
            with patch('dualcam.dg_test.atomic_json', side_effect=OSError('disk full')), patch('dualcam.dg_test.DG645.connect') as connect:
                with self.assertRaises(OSError):
                    run_dg_output_test(config, lambda e: None, threading.Event())
                connect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
