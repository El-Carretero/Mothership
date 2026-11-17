"""Offline regressions for the four findings from the November code audit."""
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace

import app_core as core


class AuditFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.engine = None

    def tearDown(self):
        if self.engine:
            self.engine.shutdown(20)
        self.temp.cleanup()

    def wait(self, predicate, timeout=4):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("Timed out waiting for coordinator")
            time.sleep(.01)

    def start_engine(self):
        cfgs = [replace(c, enabled=True, mfc_channel=c.index)
                for c in core.load_configs(self.root / "settings.json")]
        self.engine = core.Engine(cfgs, self.root, demo=True)
        self.wait(lambda: bool(self.engine.snapshot()))
        return self.engine

    def test_blocked_settings_write_does_not_block_two_channel_stop(self):
        engine = self.start_engine()
        for idx in (1, 2):
            engine.request("connect", idx).result(3)
        self.wait(lambda: all(engine.snapshot()[i]["state"] == "IDLE" for i in (1, 2)))
        for idx in (1, 2):
            engine.request("start", idx).result(3)
        self.wait(lambda: all(engine.snapshot()[i]["state"] == "RUNNING" for i in (1, 2)))
        entered, release = threading.Event(), threading.Event()
        original = core.atomic_json
        def blocked(path, data):
            if Path(path) == engine.runtime_path:
                entered.set()
                if not release.wait(5): raise TimeoutError("Test writer was not released")
            return original(path, data)
        with patch.object(core, "atomic_json", blocked):
            apply = engine.request("apply", 1, mode="MANUAL", target=20, manual=0)
            try:
                self.assertTrue(entered.wait(2))
                engine.request("stop_all").result(1)
                self.wait(lambda: all(not engine.plant.channels[i]["on"] for i in (1, 2)), 2)
                self.assertFalse(apply.done(), "Save must still be pending when both outputs turn off")
            finally:
                release.set()
            apply.result(3)

    def test_failed_apply_preserves_runtime_and_reports_error(self):
        engine = self.start_engine()
        before = (engine.channels[1].mode, engine.channels[1].target, engine.channels[1].manual)
        with patch.object(core, "atomic_json", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                engine.request("apply", 1, mode="MANUAL", target=30, manual=50).result(3)
        self.assertEqual(before, (engine.channels[1].mode, engine.channels[1].target, engine.channels[1].manual))
        self.assertFalse(engine.closed.is_set())

    def test_pending_settings_across_channels_preserve_both_saved_values(self):
        engine = self.start_engine()
        first = engine.request("apply", 1, mode="MANUAL", target=30, manual=10)
        second = engine.request("apply", 2, mode="MANUAL", target=40, manual=20)
        first.result(3); second.result(3)
        saved = json.loads(engine.runtime_path.read_text())["channels"]
        self.assertEqual(saved["1"]["manual"], 10)
        self.assertEqual(saved["2"]["manual"], 20)

    def test_blocked_config_keeps_stop_responsive_and_blocks_connection(self):
        engine = self.start_engine()
        entered, release = threading.Event(), threading.Event()
        original = core.save_configs
        def blocked(path, cfgs):
            entered.set()
            if not release.wait(5): raise TimeoutError("Test writer was not released")
            original(path, cfgs)
        cfg = replace(engine.channels[1].cfg, name="Updated")
        with patch.object(core, "save_configs", blocked):
            future = engine.request("config", 1, config=cfg)
            try:
                self.assertTrue(entered.wait(2))
                engine.request("stop_all").result(1)
                with self.assertRaisesRegex(core.ValidationError, "saving"):
                    engine.request("connect", 1).result(1)
                self.assertNotEqual(engine.channels[1].cfg.name, "Updated")
            finally:
                release.set()
            future.result(3)
        self.assertEqual(engine.channels[1].cfg.name, "Updated")

    def test_scan_completion_and_interruption_stop_before_slow_save(self):
        for finished in (True, False):
            with self.subTest(finished=finished):
                engine = core.Engine.__new__(core.Engine)
                engine.demo = True; engine.file_jobs = []
                engine.maps = core.MapRepository(self.root)
                engine.store = SimpleNamespace(directory=self.root, put=Mock())
                engine.event = Mock()
                cfg = replace(core.ChannelConfig(), scan_max_flow=60)
                rt = core.RuntimeChannel(cfg, state="SCANNING", controller=core.PressureController(cfg))
                rt.scan = core.ScanState(cfg)
                rt.scan.points = [{"flow": f, "pressure_mbar": p, "stable": True}
                                  for f,p in ((0,10),(20,20),(40,30))]
                entered, release = threading.Event(), threading.Event()
                original = core.atomic_json
                def blocked(path, data):
                    entered.set()
                    if not release.wait(4): raise TimeoutError("Test writer was not released")
                    original(path, data)
                with core.ThreadPoolExecutor(max_workers=1) as engine.file_worker:
                    with patch.object(core, "atomic_json", blocked):
                        try:
                            if finished: engine._finish_scan(rt)
                            else: engine._halt(rt)
                            self.assertTrue(entered.wait(1))
                            self.assertEqual(rt.state, "STOPPING")
                            self.assertEqual(list(rt.operations), [("SS", 0., "stop"), ("SF", False, "stop")])
                            self.assertIsNone(rt.mapping)
                            if finished:
                                with self.assertRaisesRegex(core.ValidationError, "map to finish"):
                                    engine._start(rt)
                        finally:
                            release.set()
                        while engine.file_jobs:
                            for work, *_ in list(engine.file_jobs): work.result(3)
                            engine._poll_files()
                self.assertEqual(rt.mapping is not None, finished)
                self.assertFalse(rt.map_save_pending)
                if finished:
                    self.assertIn("partial map saved", rt.message)
                    self.assertNotIn("save pending", rt.message)

    def test_disk_space_check_does_not_block_coordinator(self):
        entered, release = threading.Event(), threading.Event()
        original = core.shutil.disk_usage
        def blocked(path):
            entered.set()
            if not release.wait(5): raise TimeoutError("Test disk check was not released")
            return original(path)
        with patch.object(core.shutil, "disk_usage", blocked):
            try:
                engine = self.start_engine()
                self.assertTrue(entered.wait(2))
                engine.request("stop_all").result(1)
            finally:
                release.set()

    def test_file_queue_is_bounded_and_shutdown_drains_pending_settings(self):
        engine = self.start_engine()
        entered, release = threading.Event(), threading.Event()
        original = core.atomic_json
        def blocked(path, data):
            if Path(path) == engine.runtime_path:
                entered.set()
                if not release.wait(5): raise TimeoutError("Test writer was not released")
            return original(path, data)
        with patch.object(core, "atomic_json", blocked):
            future = engine.request("apply", 1, mode="MANUAL", target=25, manual=10)
            try:
                self.assertTrue(entered.wait(2))
                engine.request("shutdown").result(1)
                self.assertFalse(engine.closed.is_set())
            finally:
                release.set()
            engine.shutdown(5)
            future.result(1)
        self.assertEqual(json.loads(engine.runtime_path.read_text())["channels"]["1"]["manual"], 10)
        # The submission bound is independent of disk throughput.
        engine.file_jobs = [None] * 32
        with self.assertRaisesRegex(core.ControlError, "queue is full"):
            engine._submit_file(lambda: None)
        engine.file_jobs = []

    def test_start_rechecks_retained_values_against_new_limits(self):
        engine = self.start_engine()
        engine.request("apply", 1, mode="MANUAL", target=920, manual=900).result(3)
        cfg = replace(engine.channels[1].cfg, high_pressure_limit=900, flow_max=800, scan_max_flow=800)
        engine.request("config", 1, config=cfg).result(3)
        engine.request("connect", 1).result(3)
        self.wait(lambda: engine.snapshot()[1]["state"] == "IDLE")
        with self.assertRaises(core.ValidationError):
            engine.request("start", 1).result(3)
        self.assertFalse(engine.plant.channels[1]["on"])

    def test_start_checks_auto_target_and_manual_flow_independently(self):
        engine = self.start_engine()
        rt = engine.channels[1]
        engine.request("connect", 1).result(3)
        self.wait(lambda: engine.snapshot()[1]["state"] == "IDLE")
        for mode, target, manual in (("AUTO", 960, 0), ("MANUAL", 20, 1001)):
            with self.subTest(mode=mode):
                rt.mode, rt.target, rt.manual = mode, target, manual
                with self.assertRaises(core.ValidationError):
                    engine.request("start", 1).result(3)
                self.assertFalse(engine.plant.channels[1]["on"])

    def test_equivalent_numeric_configurations_share_signature(self):
        integer = replace(core.ChannelConfig(), flow_max=1500, pressure_reference=1000, cpt_b=0)
        decimal = replace(integer, flow_max=1500.0, pressure_reference=1000.0, cpt_b=0.0)
        self.assertEqual(integer.signature(), decimal.signature())
        self.assertNotEqual(integer.signature(), replace(decimal, cpt_a=.2).signature())
        self.assertNotEqual(integer.signature(), integer.signature(True))

    def test_legacy_map_loads_only_with_matching_calibration_and_identity(self):
        import hashlib
        cfg = replace(core.ChannelConfig(), flow_max=1500)
        fields = {k: getattr(cfg, k) for k in (
            "mfc_channel", "cpt_a", "cpt_b", "cpt_zero_status_is_measurement", "pressure_reference",
            "pressure_min", "pressure_max", "pressure_label", "flow_unit", "flow_max", "setup_tag")}
        fields.update(cpt_identity=cfg.cpt_serial or cfg.cpt_port.upper(),
                      nex_identity=cfg.nex_serial or cfg.nex_port.upper(), demo=False)
        signature = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        repo = core.MapRepository(self.root)
        points = [{"flow": f, "pressure_mbar": p, "stable": True} for f,p in ((0,0),(500,200),(1000,400))]
        mapping = replace(core.EquilibriumMap.build(points, cfg), signature=signature)
        path = repo.save(mapping, cfg, {})
        decimal = replace(cfg, flow_max=1500.0)
        self.assertIsNotNone(repo.load(decimal))
        self.assertIsNone(repo.load(replace(decimal, cpt_a=.2)))
        self.assertIsNone(repo.load(replace(decimal, cpt_port="OTHER")))
        self.assertIsNone(repo.load(decimal, demo=True))
        data = json.loads(path.read_text()); data["map"]["signature"] = "bad"
        path.write_text(json.dumps(data))
        self.assertIsNone(repo.load(decimal))


if __name__ == "__main__":
    unittest.main()
