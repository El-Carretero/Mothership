from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tests_dualcam'))
import test_engine as capture_tests
from test_pressure_trial import config
from full_system_trial import FullSystemTrial


def test_pressure_then_one_trigger_capture_recovery_and_common_shutdown(tmp_path):
    h=capture_tests.EngineTests();h.setUp()
    try:
        cfg,history,dg,pair=h._fake_hardware()
        run=FullSystemTrial(config(),tmp_path/'trial',demo=True,targets=(8.,12.),initial=(30.,50.),
            hold_seconds=1.,baseline_seconds=.1,max_duration=180.,recovery_seconds=.2,recovery_timeout=10.)
        with patch('dualcam.dg645.DG645',dg),patch('dualcam.cameras.MantaPair',pair):
            result=run.run()
        assert result['status']=='completed' and result['full_system_passed'],result
        assert history.count('fire')==1 and result['saved_images_verified']==102
        assert result['trigger_guard']['mono']>=result['hold_end_mono']
        assert result['stop_confirmed_both'] and result['engine_closed']
        assert all(not run.engine.plant.channels[ch]['on'] for ch in (1,2))
    finally:h.doCleanups()


def test_camera_prepare_failure_stops_both_mfcs_without_trigger(tmp_path):
    h=capture_tests.EngineTests();h.setUp()
    try:
        cfg,history,dg,pair=h._fake_hardware()
        class Broken(pair):
            def arm(self):raise RuntimeError('camera not ready')
        run=FullSystemTrial(config(),tmp_path/'failed',demo=True,targets=(8.,12.),initial=(30.,50.),
            hold_seconds=1.,baseline_seconds=.1,max_duration=180.,recovery_seconds=.2,recovery_timeout=10.)
        with patch('dualcam.dg645.DG645',dg),patch('dualcam.cameras.MantaPair',Broken):
            result=run.run()
        assert result['status']=='aborted' and not result['full_system_passed']
        assert 'fire' not in history and not result['trigger_attempted']
        assert result['stop_confirmed_both'] and result['engine_closed']
    finally:h.doCleanups()
