"""Physics-level analytic regressions; these do not claim hardware validation."""
import json

import numpy as np
import tempfile
from pathlib import Path
import unittest

from dualcam.analysis import analyze_pair, argon_density_factor, reconstruct_vertical_shear, save_analysis


def fringe_pair(phase, fx=0.125, fy=0.03125):
    y, x = np.indices(phase.shape)
    carrier = 2 * np.pi * (fx * x + fy * y)
    return 1800 + 1000 * np.cos(carrier), 1800 + 1000 * np.cos(carrier + phase)


class AnalysisTests(unittest.TestCase):
    def test_mz_recovers_gaussian_and_constant_baseline(self):
        y, x = np.indices((192, 256))
        truth = 0.65 + 1.8 * np.exp(-((x - 128) ** 2 / 45 ** 2 + (y - 96) ** 2 / 36 ** 2))
        reference, shot = fringe_pair(truth)
        result = analyze_pair(reference, shot, {}, "Mach-Zehnder")
        mask = result["valid_mask"]
        assert np.sqrt(np.mean((result["phase_rad"][mask] - truth[mask]) ** 2)) < 0.015
        assert np.nanmin(result["phase_rad"]) > 0.60  # physical DC must survive
        factor = argon_density_factor()
        assert 9.5e18 < factor < 9.8e18
        np.testing.assert_allclose(result["density_cm3"][mask], result["phase_rad"][mask] * factor)
        self.assertAlmostEqual(result["metadata"]["carrier_x"], 0.125)
        self.assertAlmostEqual(result["metadata"]["carrier_y"], 0.03125)


    def test_uniform_multiple_fringe_order_is_explicit_not_fabricated(self):
        truth = np.full((128, 160), 4.0)
        reference, shot = fringe_pair(truth, fy=0)
        result = analyze_pair(reference, shot, {}, "MZ")
        self.assertAlmostEqual(np.nanmedian(result["phase_rad"]), 4 - 2 * np.pi, places=10)
        assert result["metadata"]["absolute_fringe_order_measured"] is False
        assert np.nanmedian(result["density_cm3"]) < 0  # no hidden sign flip/clipping
        corrected = analyze_pair(reference, shot, {"phase_branch": 1}, "MZ")
        self.assertAlmostEqual(np.nanmedian(corrected["phase_rad"]), 4.0, places=10)


    def test_nomarski_ideal_model_is_explicit_and_differential_mode_has_no_density(self):
        truth = np.full((128, 160), 0.8)
        ref, img = fringe_pair(truth, fy=0)
        ideal = analyze_pair(ref, img, {}, "Nomarski")
        self.assertAlmostEqual(np.nanmedian(ideal["phase_rad"]), 0.8, places=10)
        assert ideal["metadata"]["density_status"] == "ideal_reference_arm_assumption"
        assert ideal["density_cm3"] is not None
        unavailable = analyze_pair(ref, img, {"nomarski_mode": "finite_shear", "shear_px": 0}, "Nomarski")
        assert unavailable["density_cm3"] is None
        assert unavailable["metadata"]["phase_kind"] == "vertical_shear_differential_phase"


    def test_vertical_finite_shear_exact_reconstruction(self):
        boundary = "top"
        y, x = np.indices((96, 80))
        truth = 2.2 * np.exp(-((y - 48) / 16) ** 2 - ((x - 40) / 25) ** 2)
        shear = 7
        shifted = np.zeros_like(truth)
        if boundary == "top":
            shifted[shear:] = truth[:-shear]
        else:
            shifted[:-shear] = truth[shear:]
        recovered, mask = reconstruct_vertical_shear(truth - shifted, shear, boundary=boundary)
        assert mask.all()
        np.testing.assert_allclose(recovered, truth, atol=1e-14)


    def test_invalid_shear_measurement_propagates_without_inpainting(self):
        data = np.ones((40, 40))
        valid = np.ones_like(data, bool)
        valid[10, 15] = False
        phase, mask = reconstruct_vertical_shear(data, 5, valid)
        assert not mask[10::5, 15].any()
        assert np.isnan(phase[10::5, 15]).all()
        assert mask[11::5, 15].all()


    def test_noise_reference_is_rejected_and_featureless_shot_is_masked(self):
        rng = np.random.default_rng(13)
        noise = 1800 + rng.normal(0, 15, (128, 160))
        with self.assertRaisesRegex(ValueError, "carrier"):
            analyze_pair(noise, noise, {}, "MZ")
        ref, _ = fringe_pair(np.zeros((128, 160)), fy=0)
        result = analyze_pair(ref, np.full_like(ref, 1800), {}, "MZ")
        assert not result["valid_mask"].any()
        assert np.isnan(result["phase_rad"]).all()
        assert result["density_cm3"] is None


    def test_numeric_export_is_pickle_free_and_retains_mask(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temporary.cleanup)
        tmp_path = Path(temporary.name)
        ref, img = fringe_pair(np.full((128, 160), -0.3), fy=0)
        result = analyze_pair(ref, img, {}, "MZ")
        paths = save_analysis(result, tmp_path / "20261017_000000_Exp1_000001")
        with np.load(paths["npz"], allow_pickle=False) as archive:
            assert archive["valid_mask"].dtype == np.bool_
            assert json.loads(str(archive["metadata_json"]))["negative_density_clipped"] is False
            assert np.nanmedian(archive["density_cm3"]) < 0
        for path in paths.values():
            assert Path(path).stat().st_size > 0

    def test_spatially_wrapped_gaussian_recovers_above_pi(self):
        y, x = np.indices((192, 256))
        truth = 0.2 + 5.0 * np.exp(-((x - 128) ** 2 / 45 ** 2 + (y - 96) ** 2 / 36 ** 2))
        reference, shot = fringe_pair(truth)
        result = analyze_pair(reference, shot, {}, "MZ")
        mask = result["valid_mask"]
        self.assertLess(np.sqrt(np.mean((result["phase_rad"][mask] - truth[mask]) ** 2)), 0.025)
        self.assertGreater(np.nanmax(result["phase_rad"]), 5.0)

    def test_fractional_vertical_shear_reconstruction(self):
        y, x = np.indices((96, 80))
        truth = 2.2 * np.exp(-((y - 48) / 16) ** 2 - ((x - 40) / 25) ** 2)
        shifted = np.zeros_like(truth)
        shifted[7:] += 0.5 * truth[:-7]
        shifted[8:] += 0.5 * truth[:-8]
        recovered, mask = reconstruct_vertical_shear(truth - shifted, 7.5)
        self.assertTrue(mask.all())
        np.testing.assert_allclose(recovered, truth, atol=1e-14)


if __name__ == "__main__":
    unittest.main()
