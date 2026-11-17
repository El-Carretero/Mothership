import tempfile
import threading
import unittest
from dualcam.config import default_config
from dualcam.engine import CaptureError, run_capture
from dualcam.storage import load_manifest, read_image, pixel_checksum
from hardware_simulator import simulated_hardware


class NativePipeline(unittest.TestCase):
    def setUp(self):
        try:
            import vmbpy
        except ImportError as exc:
            self.skipTest(str(exc))

    def run_case(self, fault=None, fmt='Mono12Packed'):
        with tempfile.TemporaryDirectory() as d:
            cfg = default_config()
            cfg['dg']['host'] = '127.0.0.1'  # The simulator replaces the Telnet socket.
            cfg.update(backend='hardware', output_root=d)
            cfg['acquisition'].update(duration_s=.25, fps=60, auto_analyze=False)
            for c, identifier in zip(cfg['cameras'], ('a', 'b')):
                c.update(id=identifier, pixel_format=fmt)
            with simulated_hardware(fault=fault, fault_index=5) as (cameras, instrument):
                if fault:
                    with self.assertRaises(CaptureError) as caught:
                        run_capture(cfg, lambda e:None, threading.Event())
                    path = caught.exception.experiment_path
                else:
                    path = run_capture(cfg, lambda e:None, threading.Event())
                self.assertEqual(instrument.shots, 1)
                self.assertEqual(instrument.commands.count('*TRG'), 1)
                self.assertFalse(any(c.producer_error for c in cameras))
                self.assertTrue(all(c.stopped for c in cameras))
            manifest = load_manifest(path)
            self.assertEqual(manifest['status'], 'failed' if fault else 'complete')
            self.assertEqual(manifest['reference_sequence_validated'], not fault)
            for row in manifest['shots']:
                camera = cameras[0 if row['role']=='nomarski' else 1]
                source_index = row['frame_id'] - 1000
                self.assertEqual(pixel_checksum(read_image(path/row['raw_path'])), camera.expected_hashes[source_index])
                if not fault:
                    self.assertEqual(source_index, row['index'])
            return len(manifest['shots'])

    def test_native_all_formats_through_engine_and_telnet(self):
        for fmt in ('Mono12Packed', 'Mono12', 'Mono8'):
            with self.subTest(fmt=fmt):
                self.assertEqual(self.run_case(fmt=fmt), 32)

    def test_native_faults_stop_and_never_retrigger(self):
        for fault in ('id_gap','incomplete','timestamp_reversal'):
            with self.subTest(fault=fault):
                self.assertLess(self.run_case(fault=fault), 32)

    def test_missing_first_frame_is_not_accepted_as_a_new_reference(self):
        # Contiguous later IDs alone cannot prove the first frame was received;
        # the finite requested count must also be complete before analysis.
        self.assertLess(self.run_case(fault='missing_first'), 32)

    def test_missing_last_frame_cannot_be_marked_complete(self):
        self.assertLess(self.run_case(fault='missing_last'), 32)


if __name__ == '__main__':
    unittest.main()
