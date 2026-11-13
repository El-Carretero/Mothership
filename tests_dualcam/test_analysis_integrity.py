import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import tifffile

from dualcam.analysis import _unwrap, analyze_pair, reconstruct_vertical_shear, save_analysis
from dualcam.config import default_config
from dualcam.engine import CaptureError, run_capture, run_analysis
from dualcam.storage import atomic_json, load_manifest, pixel_checksum


class AnalysisIntegrity(unittest.TestCase):
    def test_fragmented_components_keep_absolute_coordinates_and_phase(self):
        truth = np.full((200, 240), .7)
        valid = np.zeros_like(truth, bool)
        for y in range(4, 190, 10):
            for x in range(3, 230, 10):
                valid[y:y+3, x:x+3] = True
        expected = valid.copy()
        phase, metadata = _unwrap(truth, valid, 0)
        np.testing.assert_array_equal(valid, expected)
        np.testing.assert_allclose(phase[valid], .7)
        self.assertEqual(metadata['connected_components'], 19 * 23)
        self.assertEqual(metadata['branch_anchors'][0]['pixel_yx'], [4, 3])
        self.assertTrue(np.isnan(phase[~valid]).all())

    def test_skinny_components_and_removed_tiny_islands(self):
        valid = np.zeros((40, 40), bool)
        valid[3:20, 4] = True
        valid[30, 10:30] = True
        valid[25:27, 3:5] = True
        truth = np.full(valid.shape, -1.1)
        phase, metadata = _unwrap(truth, valid, 1)
        self.assertEqual(metadata['connected_components'], 2)
        self.assertEqual(metadata['unwrap_method'], 'scipy_reliability_mst')
        self.assertFalse(valid[25:27, 3:5].any())
        np.testing.assert_allclose(phase[valid], -1.1 + 2*np.pi)

    def test_top_bottom_fractional_shear_roundtrips(self):
        rng = np.random.default_rng(321)
        truth = rng.normal(0, .5, (40, 21))
        for boundary in ('top', 'bottom'):
            for shear in (.25, .9, 1, 3.1, 9.5, 39.5):
                with self.subTest(boundary=boundary, shear=shear):
                    source = truth if boundary == 'top' else truth[::-1]
                    shifted = np.empty_like(source)
                    for x in range(source.shape[1]):
                        shifted[:, x] = np.interp(np.arange(40) - shear,
                                                  np.arange(-1, 40), np.r_[0, source[:, x]], left=0)
                    differential = source - shifted
                    if boundary == 'bottom':
                        differential = differential[::-1]
                    phase, valid = reconstruct_vertical_shear(differential, shear, boundary=boundary)
                    self.assertTrue(valid.all())
                    np.testing.assert_allclose(phase, truth, atol=1e-12)

    def test_fragmented_spatial_ramps_keep_each_local_fringe_order(self):
        y, x = np.indices((80, 110))
        truth = .4*x + .3*y
        valid = np.zeros_like(truth, bool)
        regions = []
        for top in (4, 28, 55):
            for left in (3, 29, 57, 85):
                region = (slice(top, top+9), slice(left, left+11))
                valid[region] = True
                valid[top+4, left+5] = False
                regions.append(region)
        # Include a one-row component that must use the SciPy fallback.
        skinny = (slice(73, 74), slice(4, 30))
        valid[skinny] = True
        regions.append(skinny)
        wrapped = np.angle(np.exp(1j*truth))
        phase, metadata = _unwrap(wrapped, valid, 2)
        self.assertEqual(metadata['connected_components'], len(regions))
        for region in regions:
            anchor = (region[0].start, region[1].start)
            offset = truth[anchor] - wrapped[anchor]
            expected = truth[region] - offset + 4*np.pi
            np.testing.assert_allclose(phase[region][valid[region]],
                                       expected[valid[region]], atol=1e-12)
        self.assertEqual(metadata['unwrap_method'], 'mixed_skimage_and_scipy_reliability')

    def test_clipped_pixels_are_excluded_and_recorded(self):
        y, x = np.indices((128, 160))
        ref = 1800 + 1000*np.cos(2*np.pi*x/8)
        shot = 1800 + 1000*np.cos(2*np.pi*x/8 + .3)
        shot[50:60, 70:80] = 4095
        result = analyze_pair(ref, shot, {'saturation_level': 4095}, 'mz')
        self.assertFalse(result['valid_mask'][50:60, 70:80].any())
        self.assertEqual(result['metadata']['saturated_fraction'], 100 / ref.size)

    def test_failed_render_does_not_publish_half_updated_results(self):
        y, x = np.indices((64, 80))
        ref = 1800 + 1000*np.cos(2*np.pi*x/8)
        result = analyze_pair(ref, ref, {}, 'mz')
        with tempfile.TemporaryDirectory() as d:
            base = Path(d) / 'shot'
            paths = save_analysis(result, base)
            before = {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k,v in paths.items()}
            with patch('matplotlib.figure.Figure.savefig', side_effect=OSError('test plot write failure')):
                with self.assertRaises(OSError):
                    save_analysis(result, base)
            after = {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k,v in paths.items()}
            self.assertEqual(before, after)
            self.assertFalse(list(Path(d).glob('.analysis-*')))

    def test_modified_reference_is_rejected_before_analysis(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = default_config()
            cfg.update(backend='demo', output_root=d)
            cfg['acquisition'].update(mode='single', auto_analyze=False)
            path = run_capture(cfg, lambda e: None, threading.Event())
            manifest = load_manifest(path)
            row = manifest['shots'][0]
            raw = tifffile.imread(path / row['raw_path'])
            self.assertEqual(pixel_checksum(raw), row['sha256_pixels'])
            raw[0, 0] ^= 1
            tifffile.imwrite(path / row['raw_path'], raw)
            with self.assertRaisesRegex(CaptureError, 'checksum mismatch'):
                run_analysis(path, cfg['analysis'], lambda e: None, threading.Event())

    def test_duplicate_saved_sequence_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = default_config()
            cfg.update(backend='demo', output_root=d)
            cfg['acquisition'].update(mode='single', auto_analyze=False)
            path = run_capture(cfg, lambda e: None, threading.Event())
            manifest = load_manifest(path)
            manifest['shots'].append(dict(manifest['shots'][-1]))
            atomic_json(path / 'experiment.json', manifest)
            with self.assertRaisesRegex(CaptureError, 'duplicate'):
                run_analysis(path, cfg['analysis'], lambda e: None, threading.Event())


if __name__ == '__main__':
    unittest.main()
