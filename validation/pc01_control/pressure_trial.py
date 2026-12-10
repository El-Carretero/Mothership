"""PC01 bounded 200/500 mbar commissioning and hold; no DG/camera interfaces."""
import argparse
from dataclasses import replace
import json
from pathlib import Path
import time

from mfc_pair_grid import PairGrid
from mfc_unequal_pressure import UnequalPressureHold, PressureGrid
from mfc_pair_scan import core, atomic_json

TARGETS = (200., 500.)
AXES = ((150., 185., 220.), (550., 600., 650.))
IDENTITIES = {1: ('A1056OUDA', 'G9UD1XD1121S002111'), 2: ('FTSHFAVBA', 'G9UD1XD1221S002122')}


def configs_for_trial(path):
    configs = core.load_configs(path)
    if [c.index for c in configs] != [1, 2, 3] or configs[2].enabled:
        raise ValueError('Expected two enabled channels and disabled CH3')
    result = []
    for c in configs:
        if c.index in IDENTITIES:
            if (c.nex_serial, c.cpt_serial) != IDENTITIES[c.index] or c.mfc_channel != 1:
                raise ValueError('MFC/CPT physical identity mismatch')
            if c.flow_unit != 'SCCM' or not c.cpt_zero_status_is_measurement:
                raise ValueError('Unexpected commissioned units/decoder')
            ceiling = TARGETS[c.index-1]+30
            c = replace(c, nex_port='', cpt_port='', flow_max=min(c.flow_max, 1500.),
                scan_max_flow=min(c.flow_max,1500.), high_pressure_limit=ceiling,
                scan_timeout=180., scan_max_pressure=ceiling,
                setup_tag='PC01 1500 SCCM bounded 200/500 pressure feedback trial')
        result.append(c.validate())
    return result


def run_trial(configs, output, *, demo=False, axes=AXES, targets=TARGETS, observer=None,
              hold_seconds=60., grid_options=None, hold_options=None):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    grid_options = dict(grid_options or {})
    hold_options = dict(hold_options or {})
    result = dict(targets_mbar=targets, demo=demo, status='preparing', dg_commands=0, camera_commands=0)
    # STOP in the run root applies to both phases, including the inactive boundary.
    def observe(run, phase, extra):
        if (output/'STOP').exists(): raise core.ControlError('User STOP file received')
        if observer: observer(run, phase, extra)
    grid = PairGrid(configs, output/'grid', demo=demo, axes=axes, observer=observe,
                    max_duration=600., **grid_options)
    scan = grid.run()
    result['grid_status'] = scan['status']
    result['grid_stop_confirmed'] = scan.get('stop_confirmed_both',False)
    result['grid_engine_closed'] = scan.get('engine_closed',False)
    if scan['status'] != 'completed' or not result['grid_stop_confirmed'] or not result['grid_engine_closed']:
        result.update(status='grid_failed', errors=scan.get('errors',[]), stop_errors=scan.get('stop_errors',[]))
    elif (output/'STOP').exists():
        result.update(status='stopped_before_auto')
    else:
        try:
            # Fresh measured cells must enclose BOTH requested targets; no extrapolation.
            inverse = PressureGrid(scan['points']).inverse(targets)
            result['inverse'] = inverse
            hold = UnequalPressureHold(grid.configs, output/'hold', scan['points'], targets=targets,
                demo=demo, observer=observe, hold_seconds=hold_seconds, error_tolerance=1.5,
                max_duration=360., **hold_options)
            held = hold.run()
            result.update(status=held['status'], hold_passed=held.get('hold_passed',False),
                hold_metrics=held.get('hold_metrics',{}), stop_confirmed_both=held.get('stop_confirmed_both',False),
                engine_closed=held.get('engine_closed',False), errors=held.get('errors',[]),
                stop_errors=held.get('stop_errors',[]))
        except Exception as exc:
            # Construction/inversion has no I/O; the grid engine has already verified OFF and closed.
            result.update(status='auto_preparation_failed', errors=[str(exc)])
    atomic_json(output/'result.json', result)
    print(json.dumps(result), flush=True)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--execute-hardware', action='store_true')
    args = p.parse_args()
    configs = configs_for_trial(args.config)
    if not args.execute_hardware:
        print(json.dumps(dict(plan_only=True, mode='bounded_CPT_feedback_manual_steps',targets=TARGETS,
            initial_flows=[150.,550.],maximum_flow_steps=[100.,200.],hold_seconds=60.,max_duration=1200.,
            settling_timeout_seconds=[c.scan_timeout for c in configs[:2]],
            ceilings=[c.high_pressure_limit for c in configs[:2]],
            flow_limits=[c.flow_max for c in configs[:2]], stale_seconds=[c.stale_seconds for c in configs[:2]])))
        return 0
    # Never compete with the serial ports owned by the read-only monitor.
    import socket
    for port in (8765, 6064):
        with socket.socket() as probe:
            probe.settimeout(2)
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise RuntimeError('Monitor port is still listening; hardware handoff was not completed')
    from pressure_approach import PressureApproach
    result = PressureApproach(configs,args.output).run()
    return 0 if result['status']=='completed' and result.get('stop_confirmed_both') else 1


if __name__ == '__main__': raise SystemExit(main())
