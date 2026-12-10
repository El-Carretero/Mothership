from pathlib import Path
import pytest
from mfc_pair_scan import core
from mfc_pair_grid import PairGrid
from pressure_trial import configs_for_trial, run_trial


def config():
    return [core.ChannelConfig(index=i, enabled=i<3, mfc_channel=1,
        cpt_port=f'CPT{i}', nex_port=f'NEX{i}', flow_max=100., scan_max_flow=80.,
        scan_max_pressure=100., high_pressure_limit=150., flow_tolerance=2.,
        scan_dwell=.5, scan_window=3., scan_hold=.1, scan_timeout=20.,
        scan_std=.5, scan_slope=.5, scan_mean_delta=.5,
        deadband=.05, lock_error=.1, release_error=.4) for i in (1,2,3)]


def test_independent_axes_are_bounded_and_complete(tmp_path):
    run=PairGrid(config(), tmp_path/'grid', demo=True, axes=((20,40,60),(40,60,80)))
    assert run.pairs==[(20,40),(20,60),(20,80),(40,80),(40,60),(40,40),(60,40),(60,60),(60,80)]
    with pytest.raises(ValueError):PairGrid(config(),tmp_path/'bad',demo=True,axes=((20,40,60),(40,60,120)))
    with pytest.raises(ValueError):PairGrid(config(),tmp_path/'bad',demo=True,axes=((20,20,40),(40,60,80)))


def test_real_plan_uses_pinned_identities_and_lower_pressure_trips():
    cfg=configs_for_trial(Path(__file__).with_name('original_settings.json'))
    assert [c.high_pressure_limit for c in cfg[:2]]==[230.,530.]
    assert all(c.nex_port==c.cpt_port=='' and c.mfc_channel==1 for c in cfg[:2])
    assert all(c.stale_seconds==1 and c.zero_tolerance==20 for c in cfg[:2])
    assert all(c.flow_max==c.scan_max_flow==1500. for c in cfg[:2])
    assert all(c.scan_timeout==180. for c in cfg[:2])


def test_fresh_grid_to_unequal_hold_with_verified_shutdown(tmp_path):
    r=run_trial(config(), tmp_path/'trial', demo=True, axes=((20,40,60),(40,60,80)), targets=(8.,12.),
        hold_seconds=2., grid_options=dict(baseline_seconds=.1),
        hold_options=dict(baseline_seconds=.1,seed_timeout=30.,settle_timeout=60.,window_seconds=1.,stable_seconds=2.))
    assert r['status']=='completed',r
    assert r['hold_passed'] and r['stop_confirmed_both'] and r['engine_closed']
    assert r['grid_stop_confirmed'] and r['grid_engine_closed']


def test_pressure_loss_aborts_grid_and_never_enters_auto(tmp_path):
    def fault(run,phase,extra):
        if phase=='grid_settling':run.engine.plant.fault(2,'pressure loss')
    r=run_trial(config(), tmp_path/'fault', demo=True, axes=((20,40,60),(40,60,80)), targets=(8.,12.),
        observer=fault, grid_options=dict(baseline_seconds=.1))
    assert r['status']=='grid_failed' and r['grid_stop_confirmed'] and r['grid_engine_closed']
    assert not (tmp_path/'fault'/'hold').exists()
