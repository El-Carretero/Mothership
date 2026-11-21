"""Checkpointed 0..16 ms delay scan: 33 cycles, 0.5 ms steps, 50 pulses each.

The caller owns hardware access. Captures remain on the acquisition volume for
explicit offline analysis. An attempted capture is never retriggered on resume.
"""
from pathlib import Path
import json,os,shutil
from decimal import Decimal
from . import run_continuous as capture
from dualcam.storage import atomic_json
from .shared import stamp
from .archive_storage import DEFAULT_ARCHIVE_ROOT, LOCAL_RESERVE
from .packed_storage import PACKED_FRAME_BYTES

def make_plan(cycles=33,trials=50,start_ms=0.,step_ms=.5,
              reference_seconds=capture.DEFAULT_REFERENCE_SECONDS):
    if type(cycles) is not int or not 1<=cycles<=33:raise ValueError('cycles must be 1..33')
    expected_frames=capture.frames_for_trials(trials,reference_seconds)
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
        reference_seconds_per_cycle=reference_seconds,expected_frames_per_camera=expected_frames,
        expected_total_valve_pulses=cycles*trials,
        delay_definition='positive probe delay advances the DG valve burst relative to the camera timeline',
        time_axis='nominal index/60; original camera timestamps and host trigger times preserved',
        automatic_capture_retry=False,automatic_source_deletion=False,
        raw_storage='Mono12Packed',acquisition_analysis_order='capture_only_analysis_on_request')


def packed_bytes_per_cycle(plan):
    # One payload and one metadata row per frame from each full-sensor camera.
    return len(capture.IDS) * plan['expected_frames_per_camera'] * (PACKED_FRAME_BYTES + 2048)


def capture_capacity(plan):
    return {'local_bytes': plan['cycles'] * packed_bytes_per_cycle(plan) + LOCAL_RESERVE}


def check_capture_capacity(parent, plan):
    free = shutil.disk_usage(parent).free
    need = capture_capacity(plan)['local_bytes']
    if free < need:
        raise RuntimeError(f'Retaining every packed capture needs {need/1e9:.1f} GB; {free/1e9:.1f} GB available')

def classify_existing(run):
    report_path=run/'run_report.json'
    if not run.exists():return 'new'
    if report_path.is_file():
        r=json.loads(report_path.read_text(encoding='utf-8'))
        if r.get('status')=='complete' and not r.get('errors'):return 'captured'
    raise RuntimeError(f'Existing attempted/uncertain capture is not retriggered: {run}')

def execute_scan(root, plan, *, capture_fn, resume=False,
                 archive_root=DEFAULT_ARCHIVE_ROOT, select_folder=None):
    root=Path(root)
    if root.exists() and not resume:raise FileExistsError('Use --resume only for the same scan; captures are never retried')
    root.mkdir(parents=True,exist_ok=True)
    lock=root/'SCAN_LOCK';fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.close(fd)
    state=None
    try:
        state_path=root/'scan_state.json'
        if state_path.exists():
            state=json.loads(state_path.read_text(encoding='utf-8'))
            # An earlier checkpoint may record the former storage/analysis policy.
            policy_keys = {'automatic_source_deletion', 'raw_storage', 'acquisition_analysis_order'}
            prior_timing = {k:v for k,v in state['plan'].items() if k not in policy_keys}
            current_timing = {k:v for k,v in plan.items() if k not in policy_keys}
            if prior_timing != current_timing:raise ValueError('Resume plan differs from original')
            if state.get('archive_root')!=str(Path(archive_root).resolve()):raise ValueError('Resume archive destination differs')
            if state.get('routed_capture', False) != (select_folder is not None):
                raise ValueError('Resume storage routing differs from original')
        else:
            if resume:raise ValueError('Cannot resume without scan_state.json')
            state=dict(plan=plan,status='planned',started=stamp(),cycles=[],archive_root=str(Path(archive_root).resolve()))
            if select_folder is not None:
                state['routed_capture'] = True
            atomic_json(state_path,state)
        # Record the completed, durable capture before moving to the next delay.
        for i,offset in enumerate(plan['probe_delay_offsets_ms']):
            if (root/'STOP_REQUESTED').exists():raise InterruptedError('Scan stop requested before next cycle')
            entry=next((x for x in state['cycles'] if x['cycle']==i+1),None)
            if select_folder is None:
                run=root/f'cycle_{i+1:03d}_delay_{offset:07.3f}ms'
            else:
                run=Path(entry['path']) if entry else None
            classification=classify_existing(run) if run is not None else 'new'
            if select_folder is not None and entry and classification == 'new':
                raise RuntimeError(f'Recorded capture is unavailable and is not retriggered: {run}')
            if classification=='new':
                state.update(status='capturing',active_cycle=i+1);atomic_json(state_path,state)
                print('SCAN_CAPTURE_START',i+1,offset,flush=True)
                if select_folder is None:
                    result=capture_fn(run,plan['trials_per_cycle'],offset)
                else:
                    def allocate_folder():
                        nonlocal entry, run
                        run=Path(select_folder(offset)).resolve()
                        if run.exists():
                            raise FileExistsError(run)
                        if entry is None:
                            entry=dict(cycle=i+1,probe_delay_ms=offset)
                            state['cycles'].append(entry)
                        entry.update(path=str(run),capture_status='started')
                        atomic_json(state_path,state)
                        return run

                    result=capture_fn(None,plan['trials_per_cycle'],offset,allocate_folder=allocate_folder)
                    if run is None:
                        raise RuntimeError('Capture did not record a storage path')
                if result['status']!='complete':raise RuntimeError('Capture did not complete')
            else:
                result=json.loads((run/'run_report.json').read_text(encoding='utf-8'))
            if result['plan']['valve_burst_count']!=plan['trials_per_cycle'] or result['plan']['probe_delay_ms']!=offset:
                raise ValueError('Captured cycle settings differ from scan plan')
            if entry is None:
                entry=dict(cycle=i+1,probe_delay_ms=offset,path=str(run))
                state['cycles'].append(entry)
            entry['capture_status']='complete'
            entry.setdefault('analysis_status', 'deferred')
            state['cycles']=sorted(state['cycles'],key=lambda x:x['cycle']);atomic_json(state_path,state)
            print('SCAN_CAPTURE_COMPLETE',i+1,flush=True)
        state.update(status='complete',finished=stamp());atomic_json(state_path,state)
        return state
    except BaseException as exc:
        if state is not None:
            state.update(status='stopped',error=repr(exc),updated=stamp());atomic_json(root/'scan_state.json',state)
        raise
    finally:lock.unlink()
