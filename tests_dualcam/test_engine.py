"""Integration contracts for acquisition ordering, preservation and cancellation."""
import copy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from dualcam.config import default_config
from dualcam.engine import CaptureError, build_plan, run_analysis, run_capture
from dualcam.storage import load_manifest, read_image


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.cfg = default_config()
        self.cfg.update(backend="demo", output_root=self.temp.name)
        self.cfg["acquisition"].update(mode="single", auto_analyze=False)
        self.cfg["dg"].update(valve_delay_ms=10, valve_width_ms=1)
        self.events = []
        self.cancel = threading.Event()

    def test_ten_seconds_has_one_reference_plus_600_measurements(self):
        self.cfg["acquisition"].update(mode="continuous", fps=60, duration_s=10)
        plan = build_plan(self.cfg)
        self.assertEqual(plan["frame_count_per_camera"], 601)
        self.assertEqual(plan["measurement_count_per_camera"], 600)
        self.assertAlmostEqual(plan["last_measurement_s"], 10)

    def test_valve_cannot_pollute_first_reference(self):
        self.cfg["dg"]["valve_delay_ms"] = 1
        with self.assertRaisesRegex(ValueError, "vacuum reference"):
            run_capture(self.cfg, self.events.append, self.cancel)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])

    def test_single_uses_delayed_second_frame_and_preserves_precision(self):
        plan = build_plan(self.cfg)
        self.assertEqual(plan["frame_count_per_camera"], 2)
        self.assertAlmostEqual(plan["first_measurement_s"], 0.030)
        path = run_capture(self.cfg, self.events.append, self.cancel)
        manifest = load_manifest(path)
        self.assertEqual(manifest["status"], "complete")
        self.assertTrue(manifest["synthetic_data"])
        self.assertTrue(manifest["reference_sequence_validated"])
        self.assertEqual(len(manifest["shots"]), 4)
        for role in ("nomarski", "mach_zehnder"):
            rows = [r for r in manifest["shots"] if r["role"] == role]
            self.assertEqual([r["index"] for r in rows], [0, 1])
            self.assertTrue(rows[0]["is_reference"])
            self.assertFalse(rows[1]["is_reference"])
            raw = read_image(path / rows[1]["raw_path"])
            self.assertEqual(raw.dtype, np.uint16)
            self.assertLessEqual(int(raw.max()), 4095)
            self.assertGreater(int(raw.max()), 255)
            self.assertEqual(Path(rows[1]["raw_path"]).stem, manifest["name"] + "_000001")

    def _fake_hardware(self, *, gap=False, cancel_on_fire=False, actual_fps=None):
        history = []
        cfg = copy.deepcopy(self.cfg)
        cfg["backend"] = "hardware"
        cfg["cameras"][0]["id"] = "first"
        cfg["cameras"][1]["id"] = "second"
        cancel = self.cancel

        class FakeDG:
            instances = []
            def __init__(self, *args):
                self.last_trigger = None
                self.instances.append(self)
            def connect(self):
                history.append("connect")
            def configure(self, dg):
                history.append("configure/readback")
                return {"verified": True}
            def fire_once(self, before_trigger=None):
                if before_trigger is not None:
                    before_trigger()
                history.append("fire")
                self.last_trigger = {"sent_monotonic": time.monotonic()}
                if cancel_on_fire:
                    cancel.set()
                return self.last_trigger
            def wait_idle(self, timeout, stop_event=None):
                history.append("wait_idle")
                return {"idle": True}
            def close(self):
                history.append("dg_close")

        class FakePair:
            def __init__(self, cameras, fps, frame_count):
                self.info = {"fps": fps}
                if actual_fps is not None:
                    self.info["cameras"] = {cam["role"]: {
                        "fps": actual_fps, "exposure_us": cam["exposure_us"]} for cam in cameras}
                self.frames = []
                for index in range(frame_count):
                    for cam in cameras:
                        frame_id = 100 + index
                        if gap and cam["role"] == "nomarski" and index == 1:
                            frame_id += 1
                        self.frames.append({"role": cam["role"], "index": index,
                            "image": np.full((8, 9), 2048, dtype=np.uint16),
                            "frame_id": frame_id, "timestamp": index,
                            "status": "Complete", "pixel_format": "Mono12Packed", "bit_depth": 12})
            def __enter__(self):
                history.append("camera_open")
                return self
            def arm(self):
                history.append("arm")
            def check_errors(self):
                return None
            def verify_waiting_for_trigger(self):
                history.append("verify_waiting")
            def get(self, timeout):
                return self.frames.pop(0)
            def __exit__(self, *args):
                history.append("camera_close")

        return cfg, history, FakeDG, FakePair

    def test_hardware_armed_then_one_trigger_and_completion_wait(self):
        cfg, history, dg, pair = self._fake_hardware()
        with patch("dualcam.dg645.DG645", dg), patch("dualcam.cameras.MantaPair", pair):
            path = run_capture(cfg, self.events.append, self.cancel)
        self.assertEqual(history.count("fire"), 1)
        self.assertLess(history.index("configure/readback"), history.index("arm"))
        self.assertLess(history.index("arm"), history.index("fire"))
        self.assertLess(history.index("verify_waiting"), history.index("fire"))
        self.assertLess(history.index("fire"), history.index("wait_idle"))
        self.assertEqual(load_manifest(path)["status"], "complete")

    def test_gap_aborts_preserves_raw_and_does_not_replace_reference(self):
        cfg, history, dg, pair = self._fake_hardware(gap=True)
        with patch("dualcam.dg645.DG645", dg), patch("dualcam.cameras.MantaPair", pair):
            with self.assertRaises(CaptureError) as raised:
                run_capture(cfg, self.events.append, self.cancel)
        manifest = load_manifest(raised.exception.experiment_path)
        self.assertEqual(manifest["status"], "failed")
        self.assertFalse(manifest["reference_sequence_validated"])
        self.assertEqual(len(manifest["shots"]), 2)
        self.assertEqual(history.count("fire"), 1)
        self.assertIn("wait_idle", history)
        with self.assertRaisesRegex(CaptureError, "not been validated"):
            run_analysis(raised.exception.experiment_path, {}, self.events.append, self.cancel)

    def test_quantized_readback_is_preserved_in_shot_timing(self):
        actual = 59.99880002399952
        cfg, history, dg, pair = self._fake_hardware(actual_fps=actual)
        cfg["acquisition"].update(mode="continuous", fps=60, duration_s=0.03)
        with patch("dualcam.dg645.DG645", dg), patch("dualcam.cameras.MantaPair", pair):
            path = run_capture(cfg, self.events.append, self.cancel)
        manifest = load_manifest(path)
        for shot in manifest["shots"]:
            self.assertEqual(shot["nominal_timing_fps_hz"], actual)
            self.assertAlmostEqual(shot["nominal_exposure_start_s"], shot["index"] / actual)
        self.assertEqual(manifest["capture_plan"]["effective_fps"], 60)
        self.assertEqual(history.count("fire"), 1)

    def test_cancel_after_trigger_still_waits_for_dg_completion(self):
        cfg, history, dg, pair = self._fake_hardware(cancel_on_fire=True)
        with patch("dualcam.dg645.DG645", dg), patch("dualcam.cameras.MantaPair", pair):
            path = run_capture(cfg, self.events.append, self.cancel)
        self.assertEqual(load_manifest(path)["status"], "cancelled")
        self.assertEqual(history.count("fire"), 1)
        self.assertIn("wait_idle", history)
        self.assertLess(history.index("wait_idle"), history.index("dg_close"))

    def test_offline_analysis_uses_immutable_reference_and_updates_manifest(self):
        path = run_capture(self.cfg, self.events.append, self.cancel)
        before = load_manifest(path)
        original_raw_paths = [r["raw_path"] for r in before["shots"]]
        run_analysis(path, self.cfg["analysis"], self.events.append, self.cancel)
        after = load_manifest(path)
        self.assertEqual(after["analysis_status"], "complete")
        self.assertEqual(after["status"], "complete")
        self.assertEqual([r["raw_path"] for r in after["shots"]], original_raw_paths)
        for row in after["shots"]:
            if row["index"] == 0:
                self.assertNotIn("analysis_path", row)
            else:
                self.assertTrue((path / row["analysis_path"]).is_file())
                for output in row["analysis_files"].values():
                    self.assertTrue((path / output).is_file())


if __name__ == "__main__":
    unittest.main()
