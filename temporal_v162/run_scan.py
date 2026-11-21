"""Checkpointed 0..16 ms delay scan: 33 cycles, 0.5 ms steps, 50 pulses each.

Only --execute accesses hardware. An attempted capture is NEVER retriggered
on resume. Nominal-clock accuracy is recorded, not used as an execution gate.
"""
from pathlib import Path
import json,os
from decimal import Decimal
from . import run_continuous as capture
from dualcam.storage import atomic_json
from .shared import stamp
from .archive_storage import DEFAULT_ARCHIVE_ROOT

def make_plan(cycles=33,trials=50,start_ms=0.,step_ms=.5):
    if type(cycles) is not int or not 1<=cycles<=33:raise ValueError('cycles must be 1..33')
    capture.frames_for_trials(trials)
    if trials>50:raise ValueError('This storage plan supports at most 50 pulses per cycle')
    start=Decimal(str(start_ms));step=Decimal(str(step_ms))
    if not start.is_finite() or not step.is_finite() or step<=0:raise ValueError('Invalid delay step')
    offsets=[float(start+i*step) for i in range(cycles)]
    for x in offsets:
        if not 0<=x<=16:raise ValueError('Scan probe delay must remain in 0..16 ms')
        capture.timing_for_offset(x)
    return dict(version='1.6.2',cycles=cycles,trials_per_cycle=trials,
        probe_delay_offsets_ms=offsets,valve_delay_ms=[1000.-x for x in offsets],
        step_ms=float(step),first_offset_ms=float(start),period_s=2.1,
        reference_seconds_per_cycle=60.,expected_frames_per_camera=capture.frames_for_trials(trials),
        expected_total_valve_pulses=cycles*trials,
        delay_definition='positive probe delay advances the DG valve burst relative to the camera timeline',
        time_axis='nominal index/60; original camera timestamps and host trigger times preserved',
        automatic_capture_retry=False,automatic_source_deletion='after_verified_archive',
        acquisition_analysis_order='capture_analyze_archive_verify_cleanup_each_cycle')

def classify_existing(run):
    report_path=run/'run_report.json'
    if not run.exists():return 'new'
    if report_path.is_file():
        r=json.loads(report_path.read_text(encoding='utf-8'))
        if r.get('status')=='complete' and not r.get('errors'):return 'captured'
    raise RuntimeError(f'Existing attempted/uncertain capture is not retriggered: {run}')

def execute_scan(root, plan, *, capture_fn, resume=False, analysis_fn=None,
                 archive_root=DEFAULT_ARCHIVE_ROOT):
    if analysis_fn is None:analysis_fn=lambda run:perform_analysis(run,archive_root)
    root=Path(root)
    if root.exists() and not resume:raise FileExistsError('Use --resume only for the same scan; captures are never retried')
    root.mkdir(parents=True,exist_ok=True)
    lock=root/'SCAN_LOCK';fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.close(fd)
    state=None
    try:
        state_path=root/'scan_state.json'
        if state_path.exists():
            state=json.loads(state_path.read_text(encoding='utf-8'))
            if state['plan']!=plan:raise ValueError('Resume plan differs from original')
            if state.get('archive_root')!=str(Path(archive_root).resolve()):raise ValueError('Resume archive destination differs')
        else:
            if resume:raise ValueError('Cannot resume without scan_state.json')
            state=dict(plan=plan,status='planned',started=stamp(),cycles=[],archive_root=str(Path(archive_root).resolve()))
            atomic_json(state_path,state)
        # Complete and verify cleanup for this cycle before any subsequent capture.
        for i,offset in enumerate(plan['probe_delay_offsets_ms']):
            if (root/'STOP_REQUESTED').exists():raise InterruptedError('Scan stop requested before next cycle')
            run=root/f'cycle_{i+1:03d}_delay_{offset:07.3f}ms'
            classification=classify_existing(run)
            if classification=='new':
                state.update(status='capturing',active_cycle=i+1);atomic_json(state_path,state)
                print('SCAN_CAPTURE_START',i+1,offset,flush=True)
                result=capture_fn(run,plan['trials_per_cycle'],offset)
                if result['status']!='complete':raise RuntimeError('Capture did not complete')
            else:
                result=json.loads((run/'run_report.json').read_text(encoding='utf-8'))
            if result['plan']['valve_burst_count']!=plan['trials_per_cycle'] or result['plan']['probe_delay_ms']!=offset:
                raise ValueError('Captured cycle settings differ from scan plan')
            entry=next((x for x in state['cycles'] if x['cycle']==i+1),None)
            if entry is None:
                entry=dict(cycle=i+1,probe_delay_ms=offset,path=str(run))
                state['cycles'].append(entry)
            entry['capture_status']='complete'
            state['cycles']=sorted(state['cycles'],key=lambda x:x['cycle']);atomic_json(state_path,state)
            print('SCAN_CAPTURE_COMPLETE',i+1,flush=True)
            if (root/'STOP_REQUESTED').exists():raise InterruptedError('Scan stop requested before analysis')
            state.update(status='analyzing',active_cycle=entry['cycle']);atomic_json(state_path,state)
            print('SCAN_ANALYSIS_START',i+1,flush=True)
            result=analysis_fn(run)
            if result['status']!='complete':raise RuntimeError('Analysis did not complete')
            if not result.get('archive_root') or result.get('cleanup',{}).get('status')!='complete':
                raise RuntimeError('Verified archive and local cleanup must finish before the next capture')
            entry['analysis_status']='complete';entry['archive_root']=result.get('archive_root')
            entry['analysis_seconds_including_cleanup']=result.get('elapsed_seconds_including_cleanup')
            entry['cleanup_status']=result['cleanup']['status'];atomic_json(state_path,state)
            print('SCAN_CYCLE_COMPLETE',i+1,'archive_verified_and_local_cleaned',flush=True)
        state.update(status='complete',finished=stamp());atomic_json(state_path,state)
        return state
    except BaseException as exc:
        if state is not None:
            state.update(status='stopped',error=repr(exc),updated=stamp());atomic_json(root/'scan_state.json',state)
        raise
    finally:lock.unlink()


def perform_analysis(run,archive_root=DEFAULT_ARCHIVE_ROOT):
    from .analyze_dual import main
    return main(run,archive_root=archive_root,delete_local=True)
