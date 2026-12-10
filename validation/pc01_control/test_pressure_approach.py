from dataclasses import replace
from pathlib import Path
import pytest
from pressure_trial import configs_for_trial
from pressure_approach import PressureApproach
from test_pressure_trial import config


def run_sim(tmp_path,**kw):
    cfg=kw.pop('configs',config())
    run=PressureApproach(cfg,tmp_path/'run',demo=True,targets=(8.,12.),initial=(30.,50.),
        hold_seconds=1.,baseline_seconds=.1,max_duration=180.,**kw)
    result=run.run()
    assert result['stop_confirmed_both'] and result['engine_closed'],result
    for ch in (1,2):
        assert run.engine.plant.channels[ch]['on'] is False
        assert run.engine.plant.channels[ch]['setpoint']==0.
    return run,result


def test_real_1500_limit_and_rejection_above_limit(tmp_path):
    cfg=configs_for_trial(Path(__file__).with_name('original_settings.json'))
    run=PressureApproach(cfg,tmp_path/'plan')
    assert all(c.flow_max==c.scan_max_flow==1500 for c in run.configs[:2])
    assert [c.high_pressure_limit for c in run.configs[:2]]==[230.,530.]
    with pytest.raises(ValueError):PressureApproach(cfg,tmp_path/'bad',initial=(1500.01,500))


def test_feedback_reaches_unequal_targets_and_checks_full_rate_data(tmp_path):
    run,r=run_sim(tmp_path)
    assert r['status']=='completed' and r['hold_passed'],r
    assert len(r['points'])>1
    assert all(v['n']>10 and v['passed'] for v in r['hold_metrics'].values())


def test_pressure_loss_stops_both(tmp_path):
    fired=[]
    def lose(run,phase,extra):
        if phase=='grid_settling' and not fired:
            fired.append(1); run.engine.plant.fault(2,'pressure loss')
    run,r=run_sim(tmp_path,observer=lose)
    assert fired and r['status']=='aborted' and not r['hold_passed']


def test_unreachable_target_stops_at_configured_flow_ceiling(tmp_path):
    cfg=[replace(c,flow_max=50.,scan_max_flow=50.) for c in config()]
    run,r=run_sim(tmp_path,configs=cfg)
    assert r['status']=='aborted' and 'flow boundary' in ' '.join(r['errors']),r
    assert all(max(p)<=50 for p in run.pairs)


def test_pressure_trip_stops_both(tmp_path):
    fired=[]
    def trip(run,phase,extra):
        if phase=='grid_settling' and not fired:
            fired.append(1); run.engine.plant.fault(1,'high pressure')
    run,r=run_sim(tmp_path,observer=trip)
    assert fired and r['status']=='aborted' and not r['hold_passed']
