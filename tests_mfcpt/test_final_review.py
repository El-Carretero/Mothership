from dataclasses import replace, asdict
from pathlib import Path
from types import SimpleNamespace
import json
import tempfile
import unittest

from app_core import ChannelConfig, Engine, RuntimeChannel, ValidationError, database_transaction, history_plot, range_config


class FinalReviewTests(unittest.TestCase):
    def test_last_owner_cleanup_reserves_bus_before_close_begins(self):
        engine = Engine.__new__(Engine)
        engine.demo = True
        first = RuntimeChannel(ChannelConfig(index=1), state="DISCONNECTING")
        third = RuntimeChannel(ChannelConfig(index=3, name="CH3", enabled=True, mfc_channel=3))
        engine.channels = {1: first, 3: third}
        engine.owners = {("DEMO", 1): 1}; engine.cpt_owners = {"DEMO1": 1}
        engine.buses = {"DEMO": SimpleNamespace(closed=False, cfg=first.cfg)}
        with self.assertRaisesRegex(ValidationError, "being released"):
            engine._connect(third)
        self.assertEqual(third.state, "OFFLINE")

    def test_mixed_calibration_does_not_claim_last_basis_for_entire_range(self):
        before = asdict(ChannelConfig())
        after = {**before, "cpt_a": .2, "pressure_label": "Changed conversion"}
        metadata = {"channels": [before], "configurations": [{"wall": 10, "channel": 1, "config": after}]}
        whole = range_config(metadata, 1, 0, 20)
        self.assertIn("Mixed pressure", whole["pressure_label"])
        self.assertEqual(whole["flow_unit"], before["flow_unit"])
        selected = range_config(metadata, 1, 11, 20)
        self.assertEqual(selected["pressure_label"], "Changed conversion")

    def test_history_bin_does_not_average_away_missing_measurement(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "session.sqlite"
            with database_transaction(path) as conn:
                conn.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
                CREATE TABLE pressure(channel INTEGER,wall REAL,value REAL);
                CREATE TABLE telemetry(channel INTEGER,wall REAL,pressure REAL,target REAL,flow_actual REAL,flow_acknowledged REAL);
                """)
                conn.execute("INSERT INTO metadata VALUES ('session',?)", (json.dumps({"channels": [asdict(ChannelConfig())]}),))
                conn.executemany("INSERT INTO pressure VALUES (1,?,?)", [(1000, 10), (1000.1, 11)])
                conn.executemany("INSERT INTO telemetry VALUES (1,?,?,10,?,20)", [(1000, 10, 20), (1000.1, None, None)])
            plotted = history_plot(path, 1, 1000, 1100, max_points=10)
            self.assertIsNone(plotted["pressure"][0][1])
            self.assertIsNone(plotted["control"][0]["pressure"])
            self.assertIsNone(plotted["control"][0]["flow_actual"])


if __name__ == "__main__":
    unittest.main()
