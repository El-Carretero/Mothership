"""Numerical domain and actual AUTO/shared-stop checks; simulated I/O only."""
from contextlib import redirect_stdout
import io
from pathlib import Path
import tempfile
import unittest

from mfc_unequal_pressure import PressureGrid,UnequalPressureHold,core


def grid(function,levels=(0.,40.,80.)):
    return [dict(flow1_sccm=q1,flow2_sccm=q2,
                 channels={str(ch):dict(pressure_mbar=p) for ch,p in enumerate(function(q1,q2),1)})
            for q1 in levels for q2 in levels]


class GridTests(unittest.TestCase):
    def test_bilinear_coupled_inverse_and_no_joint_domain_extrapolation(self):
        model=PressureGrid(grid(lambda x,y:(20+.7*x+.2*y+.002*x*y,10+.1*x+.8*y+.001*x*y)))
        for flows in ((11.,62.),(40.,40.),(75.,5.)):
            targets=model.evaluate(*flows)
            result=model.inverse(targets)
            for actual,expected in zip(result['flows_sccm'],flows):
                self.assertAlmostEqual(actual,expected,places=4)
            self.assertLess(result['residual_mbar'],.1)
        # Each component individually lies inside its scalar range, but this
        # cross-extreme target is outside the joint pressure quadrilateral.
        with self.assertRaises(ValueError):
            model.inverse((20.,88.4))
        with self.assertRaises(ValueError):
            model.evaluate(-1,40)

    def test_singular_and_ambiguous_grids_are_rejected(self):
        singular=PressureGrid(grid(lambda x,y:(x+y,2*x+2*y)))
        with self.assertRaises(ValueError): singular.inverse((60.,120.))
        folded=PressureGrid(grid(lambda x,y:((x-40)**2,y)))
        with self.assertRaises(ValueError): folded.inverse((800.,20.))


class UnequalEngineTests(unittest.TestCase):
    def setUp(self):
        base=Path(__file__).resolve().parent/'unequal_hold_selfcheck'
        base.mkdir(exist_ok=True)
        self.temp=tempfile.TemporaryDirectory(dir=base)
        if not Path(self.temp.name).resolve().is_relative_to(base):
            raise RuntimeError('Test cleanup outside intended directory')
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.cfg=[core.ChannelConfig(index=i,name=f'CH{i}',enabled=i<3,mfc_channel=1,
            cpt_port=f'DEMO-CPT{i}',nex_port=f'NEX{i}',flow_max=100.,scan_max_flow=80.,
            scan_max_pressure=100.,high_pressure_limit=150.,flow_tolerance=2.,
            scan_std=.3,scan_slope=.15,scan_mean_delta=.3,deadband=.05,
            lock_error=.1,release_error=.4) for i in (1,2,3)]

    def execute(self,name,observer=None):
        run=UnequalPressureHold(self.cfg,self.root/name,grid(lambda x,y:(.22*x+.3,.22*y-.0)),
            targets=(8.,12.),demo=True,max_duration=90.,baseline_seconds=.1,
            seed_timeout=30.,settle_timeout=60.,window_seconds=1.,stable_seconds=3.,
            hold_seconds=1.,error_tolerance=.7,std_limit=.3,slope_limit=.15,observer=observer)
        with redirect_stdout(io.StringIO()): result=run.run()
        self.assertTrue(result['engine_closed'],result)
        self.assertTrue(result['stop_confirmed_both'],result)
        for ch in (1,2):
            self.assertFalse(run.engine.plant.channels[ch]['on'])
            self.assertEqual(run.engine.plant.channels[ch]['setpoint'],0.)
        return run,result

    def test_distinct_auto_targets_and_conditional_maps(self):
        run,result=self.execute('complete')
        self.assertEqual(result['status'],'completed',result)
        self.assertTrue(result['hold_completed'])
        self.assertEqual(result['targets_mbar'],{1:8.,2:12.})
        self.assertNotEqual(run.feedforward[1],run.feedforward[2])
        self.assertGreater(result['hold_metrics']['1']['max_abs_trim_sccm'],.1)
        self.assertEqual({c['mode'] for c in result['auto_settled']['channels'].values()},{'AUTO'})
        self.assertLess(abs(result['hold_metrics']['1']['mean_mbar']-8),.7)
        self.assertLess(abs(result['hold_metrics']['2']['mean_mbar']-12),.7)
        for ch in (1,2):
            self.assertEqual(run.maps[ch].source,'provisional_conditional_grid_seed')
            self.assertLessEqual(run.configs[ch-1].trim_limit,50.)
            self.assertNotEqual(run.configs[ch-1].setup_tag,self.cfg[ch-1].setup_tag)

    def test_pressure_fault_in_hold_stops_both(self):
        injected=[]
        def observe(run,phase,extra):
            if phase=='hold' and not injected:
                injected.append(True); run.engine.plant.fault(2,'pressure loss')
        run,result=self.execute('fault',observe)
        self.assertTrue(injected)
        self.assertEqual(result['status'],'aborted',result)
        self.assertFalse(result['hold_completed'])
        self.assertFalse(result.get('hold_passed',False))


if __name__=='__main__': unittest.main()
