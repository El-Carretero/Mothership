import unittest
from dualcam.dg645 import DG645, DG645Error
from dualcam.config import default_config
from dualcam.engine import build_plan
from test_dg645 import simulator


class DualValveWiringTests(unittest.TestCase):
    def timing(self):
        return dict(wiring_profile='dual_valve', valve_delay_ms=50,
                    valve_width_ms=100, valve2_delay_ms=80, valve2_width_ms=120)

    def test_four_outputs_independent_valves_and_common_camera_start(self):
        with simulator() as (dg, inst):
            dg.connect()
            snap = dg.configure(self.timing())
            expected = dict(A=.05, B=.15, C=.08, D=.2, E=0, F=20e-6, G=0, H=20e-6)
            for edge, value in expected.items():
                self.assertAlmostEqual(snap['absolute_delays_s'][edge], value)
            self.assertEqual(snap['outputs']['GH']['amplitude_v'], 5)
            self.assertEqual(inst.shots, 0)
            dg.fire_once()
            dg.wait_idle(1)
            self.assertEqual(inst.shots, 1)

    def test_gh_camera_readback_mismatch_prevents_trigger(self):
        with simulator() as (dg, inst):
            dg.connect(); dg.configure(self.timing())
            inst.outputs[4]['LAMP'] = .5
            with self.assertRaises(DG645Error): dg.fire_once()
            self.assertEqual(inst.shots, 0)

    def test_second_valve_controls_reference_and_capture_guards(self):
        cfg = default_config(); cfg['backend'] = 'demo'
        cfg['dg'].update(self.timing())
        self.assertAlmostEqual(build_plan(cfg)['dg_scheduled_end_s'], .2)
        cfg['dg']['valve2_delay_ms'] = 0
        with self.assertRaises(ValueError): build_plan(cfg)
        cfg['dg']['valve2_delay_ms'] = 1500
        with self.assertRaises(ValueError): build_plan(cfg)

    def test_invalid_profile_and_second_valve_rejected_before_writes(self):
        with simulator() as (dg, inst):
            dg.connect(); before = list(inst.commands)
            for timing in ({'wiring_profile':'typo'}, {**self.timing(),'valve2_width_ms':-1},
                           {**self.timing(),'valve2_amplitude_v':float('nan')}):
                with self.assertRaises(DG645Error): dg.configure(timing)
                self.assertEqual(inst.commands, before)
