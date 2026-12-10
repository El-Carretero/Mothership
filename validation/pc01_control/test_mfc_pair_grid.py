"""Unequal paired plateaus and common-stop tests with production Engine demo I/O."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from mfc_pair_grid import PairGrid, serpentine_grid
from mfc_pair_scan import core


class PairGridTests(unittest.TestCase):
    def setUp(self):
        test_root = Path(__file__).resolve().parent / "pair_grid_selfcheck"
        test_root.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=test_root)
        if not Path(self.temp.name).resolve().is_relative_to(test_root):
            raise RuntimeError("Test cleanup path is outside the intended test directory")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.configs = [core.ChannelConfig(
            index=i, name=f"CH{i}", enabled=i < 3, mfc_channel=1,
            cpt_port=f"DEMO-CPT{i}", nex_port=f"NEX{i}",
            flow_max=100., scan_max_flow=80., scan_max_pressure=100.,
            high_pressure_limit=150., slew_per_second=100.,
            scan_dwell=.5, scan_window=3., scan_hold=.1, scan_timeout=20.,
            flow_tolerance=2., scan_std=.5, scan_slope=.5, scan_mean_delta=.5)
            for i in (1, 2, 3)]

    def run_grid(self, name, observer=None):
        run = PairGrid(self.configs, self.root / name, [10., 20.], demo=True,
                       max_duration=90., baseline_seconds=.1, observer=observer)
        with redirect_stdout(io.StringIO()):
            result = run.run()
        self.assertTrue(run.engine.closed.is_set(), result)
        self.assertTrue(result["stop_confirmed_both"], result)
        for ch in (1, 2):
            self.assertFalse(run.engine.plant.channels[ch]["on"])
            self.assertEqual(run.engine.plant.channels[ch]["setpoint"], 0.)
        return run, result

    def test_unequal_grid_has_common_stable_windows_and_serpentine_order(self):
        expected = [(300.,300.), (300.,600.), (300.,900.),
                    (600.,900.), (600.,600.), (600.,300.),
                    (900.,300.), (900.,600.), (900.,900.)]
        self.assertEqual(serpentine_grid([300., 600., 900.]), expected)
        run, result = self.run_grid("complete")
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([(p["flow1_sccm"], p["flow2_sccm"]) for p in result["points"]],
                         [(10.,10.), (10.,20.), (20.,20.), (20.,10.)])
        for point in result["points"]:
            self.assertGreaterEqual(point["common_window_start_mono"], point["common_tracking_since_mono"])
            for ch in (1, 2):
                values = point["channels"][str(ch)]
                desired = point[f"flow{ch}_sccm"]
                self.assertLess(abs(values["flow_acknowledged"]-desired), .25)
                self.assertLessEqual(abs(values["flow_actual"]-desired), 2.)
                self.assertGreaterEqual(values["duration"], 3.)
                self.assertGreaterEqual(values["n"], 10)
        saved = json.loads((run.output / "grid_points.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, result["points"])
        self.assertTrue((run.output / "grid_points.csv").is_file())

    def test_one_pressure_limit_stops_both_and_preserves_completed_pairs(self):
        injected = []
        def inject(run, phase, extra):
            if phase == "point_complete" and not injected:
                injected.append(True)
                run.engine.plant.fault(2, "high pressure")
        run, result = self.run_grid("pressure_fault", observer=inject)
        self.assertTrue(injected)
        self.assertEqual(result["status"], "aborted", result)
        self.assertEqual(len(result["points"]), 1, result)
        self.assertTrue(any("pressure" in message.lower() for message in result["errors"]), result)
        saved = json.loads((run.output / "grid_points.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, result["points"])


if __name__ == "__main__":
    unittest.main()
