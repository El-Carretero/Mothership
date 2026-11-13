"""Chart/history regressions that do not require a display or real instruments."""
import csv
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import matplotlib
matplotlib.use("Agg")
from matplotlib.backends.backend_agg import FigureCanvasAgg
from app_core import (TrendFigure, database_transaction, display_number, export_recording, history_inspect,
                      history_plot, history_view_range, map_figure)


class TrendTests(unittest.TestCase):
    def chart(self):
        chart = TrendFigure(); FigureCanvasAgg(chart.figure)
        return chart

    def test_live_width_is_constant_and_oldest_data_does_not_rebase_time(self):
        chart = self.chart()
        rows = [{"wall": t, "pressure": 12., "flow_actual": 30.,
                 "flow_acknowledged": 31., "target": 12.} for t in (900., 950., 1000., 1009.)]
        chart.update(rows, 1010., 60.)
        self.assertEqual(tuple(chart.axes[1].get_xlim()), (-60., 0.))
        finite_x = [x for x, y in zip(*chart.p_line.get_data()) if math.isfinite(y)]
        self.assertEqual(finite_x, [-60., -10., -1.])
        chart.update(rows, 1020., 60.)
        self.assertEqual(tuple(chart.axes[1].get_xlim()), (-60., 0.))
        finite_x = [x for x, y in zip(*chart.p_line.get_data()) if math.isfinite(y)]
        self.assertEqual(finite_x, [-20., -11.])

    def test_history_window_does_not_shrink_near_recording_end(self):
        self.assertEqual(history_view_range(1000., 1100., 95., "60"), (1040., 1100., 40.))
        self.assertEqual(history_view_range(1000., 1005., 0., "60"), (1000., 1060., 0.))
        self.assertEqual(history_view_range(1000., 1100., 95., "All"), (1000., 1100., 0.))

    def test_missing_pressure_and_flow_are_gaps_not_zero(self):
        chart = self.chart()
        rows = [{"wall": 1000., "pressure": 2., "flow_actual": 3.},
                {"wall": 1000.1, "pressure": None, "flow_actual": None},
                {"wall": 1003., "pressure": 2.1, "flow_actual": 3.1}]
        chart.update(rows, 1004., 10.)
        self.assertEqual(sum(math.isnan(y) for y in chart.p_line.get_ydata()), 2)
        self.assertEqual(sum(math.isnan(y) for y in chart.flow_line.get_ydata()), 2)
        self.assertEqual(display_number(None), "—")
        self.assertEqual(display_number(0.), "0")
        self.assertEqual(display_number(.000123456), "0.000123456")

    def test_target_band_and_pressure_basis_are_visible_and_removed_in_manual(self):
        chart = self.chart()
        rows = [{"wall": 1000., "pressure": 10., "target": 10.}]
        chart.update(rows, 1000., 10., target_tolerance=.35, pressure_label="Absolute pressure, calibrated", unit="sccm")
        self.assertIsNotNone(chart.target_band)
        self.assertIn("calibrated", chart.axes[0].get_title(loc="left"))
        self.assertEqual(chart.axes[1].get_ylabel(), "Flow (sccm)")
        self.assertLess(chart.axes[0].get_ylim()[0], 9.65)
        self.assertGreater(chart.axes[0].get_ylim()[1], 10.35)
        chart.update([{"wall": 1000., "pressure": 10., "target": None}], 1000., 10., target_tolerance=.35)
        self.assertIsNone(chart.target_band)

    def test_auto_y_off_keeps_limits_while_data_still_updates(self):
        chart = self.chart()
        chart.update([{"wall": 1000., "pressure": 10.}], 1000., 10.)
        limits = chart.axes[0].get_ylim()
        chart.update([{"wall": 1001., "pressure": 100.}], 1001., 10., autoscale=False)
        self.assertEqual(chart.axes[0].get_ylim(), limits)
        self.assertIn(100., chart.p_line.get_ydata())

    def test_history_envelope_preserves_short_excursions(self):
        chart = self.chart()
        chart.update([], 1060., 60., live=False, pressure_rows=[(1000., 10., 2., 90.), (1001., 12., 9., 20.)])
        self.assertIsNotNone(chart.envelope)
        self.assertGreater(chart.axes[0].get_ylim()[1], 90.)
        self.assertEqual(tuple(chart.axes[1].get_xlim()), (0., 60.))

    def test_cursor_is_an_overlay_and_does_not_change_limits(self):
        chart = self.chart(); chart.update([], 1060., 60., live=False)
        before = chart.axes[1].get_xlim()
        chart.set_cursor(25.)
        self.assertTrue(all(line.get_visible() for line in chart.cursor_lines))
        self.assertEqual(chart.axes[1].get_xlim(), before)
        chart.set_cursor()
        self.assertFalse(any(line.get_visible() for line in chart.cursor_lines))

    def test_map_uses_configured_units_and_basis(self):
        figure = map_figure([(10., 100.), (20., 200.)], "sccm", "Legacy conversion — verify")
        self.assertEqual(figure.axes[0].get_xlabel(), "Flow (sccm)")
        self.assertIn("verify", figure.axes[0].get_title(loc="left"))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.root = Path(self.temp.name)
        self.path = self.root / "session.sqlite"
        cfg = {"index": 1, "flow_unit": "sccm", "pressure_label": "Calibrated absolute pressure",
               "stale_seconds": 1., "poll_interval": .2, "serial_timeout": .4, "lock_error": .35}
        with database_transaction(self.path) as conn:
            conn.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE configurations(id INTEGER PRIMARY KEY,wall REAL,channel INTEGER,config_json TEXT);
                CREATE TABLE pressure(id INTEGER PRIMARY KEY,channel INTEGER,wall REAL,value REAL);
                CREATE INDEX pressure_time ON pressure(channel,wall);
                CREATE TABLE telemetry(id INTEGER PRIMARY KEY,channel INTEGER,wall REAL,pressure REAL,target REAL,
                    flow_actual REAL,flow_acknowledged REAL,flow_requested REAL,flow_commanded REAL);
                CREATE INDEX telemetry_time ON telemetry(channel,wall);
                CREATE TABLE events(id INTEGER PRIMARY KEY,wall REAL,message TEXT);
            """)
            conn.execute("INSERT INTO metadata VALUES (?,?)", ("session", json.dumps({"channels": [cfg]})))
            for wall, pressure in ((1000., 9.8), (1000.01, 10.2)):
                conn.execute("INSERT INTO pressure(channel,wall,value) VALUES (1,?,?)", (wall, pressure))
                conn.execute("INSERT INTO telemetry(channel,wall,pressure,target,flow_actual,flow_acknowledged,flow_requested,flow_commanded) "
                             "VALUES (1,?,?,10,175,180,200.5,190)", (wall, pressure))

    def tearDown(self): self.temp.cleanup()

    def test_cursor_reads_exact_data_instead_of_bin_mean(self):
        binned = history_plot(self.path, 1, 1000., 1010., max_points=10)
        self.assertEqual(binned["pressure"][0][1], 10.)
        exact = history_inspect(self.path, 1, 1000.01, 1000., 1010.)
        self.assertEqual(exact["pressure"], 10.2)
        self.assertEqual(exact["pressure_wall"], 1000.01)
        self.assertEqual(exact["flow_actual"], 175.)
        self.assertEqual(exact["flow_acknowledged"], 180.)
        self.assertEqual(exact["flow_requested"], 200.5)
        self.assertEqual(exact["flow_commanded"], 190.)

    def test_cursor_in_gap_does_not_show_an_old_sample(self):
        exact = history_inspect(self.path, 1, 1005., 1000., 1010.)
        self.assertIsNone(exact["pressure"])
        self.assertIsNone(exact["flow_actual"])
        self.assertIsNone(exact["control_wall"])

    def test_export_keeps_raw_rows_and_configured_units(self):
        paths = export_recording(self.path, self.root / "exports", 1, 1000., 1010., formats=("png", "svg"))
        pressure_csv = next(p for p in paths if p.name.endswith("_pressure.csv"))
        with pressure_csv.open(encoding="utf-8-sig", newline="") as file:
            rows = list(csv.DictReader(file))
        self.assertEqual([float(row["value"]) for row in rows], [9.8, 10.2])
        metadata = json.loads(next(p for p in paths if p.name.endswith("_metadata.json")).read_text())
        self.assertTrue(metadata["raw_csv_is_unbinned"])
        self.assertEqual(metadata["source_metadata"]["channels"][0]["flow_unit"], "sccm")
        self.assertTrue(all(p.stat().st_size > 0 for p in paths))

    def test_legacy_control_cursor_retains_actual_and_setpoint(self):
        legacy = self.root / "old.db"
        with database_transaction(legacy) as conn:
            conn.execute("CREATE TABLE control_log(t_unix REAL,pressure_mbar REAL,target_mbar REAL,flow_actual REAL,flow_sp REAL)")
            conn.execute("INSERT INTO control_log VALUES (1000,12,13,14,15)")
        exact = history_inspect(legacy, 1, 1000., 990., 1010.)
        self.assertEqual(exact["pressure"], 12.)
        self.assertEqual(exact["flow_actual"], 14.)
        self.assertEqual(exact["flow_acknowledged"], 15.)
        self.assertIsNone(exact["flow_requested"])


if __name__ == "__main__": unittest.main()
