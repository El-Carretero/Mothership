"""Checkpointed 0..16 ms delay scan: 33 cycles, 0.5 ms steps, 50 pulses each.

The caller owns hardware access. Captures remain on the acquisition volume for
explicit offline analysis. An attempted capture is never retriggered on resume.
"""
from pathlib import Path
import json,os,re,shutil
from decimal import Decimal
from . import run_continuous as capture
from dualcam.storage import atomic_json
from .shared import stamp
from .archive_storage import DEFAULT_ARCHIVE_ROOT, LOCAL_RESERVE
from .packed_storage import FRAME_LEDGER, PACKED_FILE, PACKED_FRAME_BYTES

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

def confirmed_unfired(report):
    """Require a terminal no-send and disarm receipt before allowing reuse."""
    trigger = report.get('dg_last_trigger') or {}
    errors = report.get('errors')
    camera_errors = (report.get('camera_health') or {}).get('errors', [])
    if not (
        report.get('status') == 'failed'
        and report.get('finished')
        and report.get('valve_start') is None
        and trigger.get('stage') == 'camera_start'
        and trigger.get('status') == 'sent'
        and report.get('finite_burst_may_continue_after_failure') is False
        and report.get('dg_disarmed_before_any_valve_trigger') is True
        and (report.get('raw_storage') or {}).get('finalized') is True
        and isinstance(errors, list)
        and not str(report.get('error') or '').lower().startswith(('stop_requested', 'stop requested', 'capture stop requested'))
    ):
        return False
    if not errors:
        return True
    return (
        errors == camera_errors
        and all(re.search(r'frame [0-9]+ status (Incomplete|TooSmall|Invalid)\b', error)
                for error in errors)
    )


def classify_existing(run, *, allow_unfired=False):
    report_path=run/'run_report.json'
    if not run.exists():return 'new'
    if report_path.is_file():
        report=json.loads(report_path.read_text(encoding='utf-8'))
        if report.get('status')=='complete' and not report.get('errors'):
            return 'captured'
        if allow_unfired and confirmed_unfired(report):
            return 'unfired'
    raise RuntimeError(f'Existing attempted/uncertain capture is not retriggered: {run}')


def verify_saved_capture(run, report, plan, offset):
    """Check a terminal DG receipt and complete packed storage before reuse."""
    capture_plan = report.get('plan') or {}
    trigger = report.get('valve_start') or {}
    completion = report.get('valve_completion') or {}
    storage = report.get('raw_storage') or {}
    frame_count = plan['expected_frames_per_camera']
    counts = dict.fromkeys(capture.IDS, frame_count)
    size = len(counts) * frame_count * PACKED_FRAME_BYTES
    if not (
        report.get('status') == 'complete'
        and report.get('errors') == []
        and report.get('saved') == counts
        and capture_plan.get('valve_burst_count') == plan['trials_per_cycle']
        and capture_plan.get('probe_delay_ms') == offset
        and trigger.get('status') == 'sent'
        and trigger.get('stage') == 'valves'
        and trigger.get('trigger_count') == 1
        and trigger.get('configured_valve_pulses') == plan['trials_per_cycle']
        and completion.get('idle') is True
        and (completion.get('insr') or 0) & 8
        and storage.get('format') == 'Mono12Packed'
        and storage.get('finalized') is True
        and storage.get('file') == PACKED_FILE
        and storage.get('ledger') == FRAME_LEDGER
        and storage.get('size_bytes') == size
        and (run/PACKED_FILE).stat().st_size == size
        and (run/FRAME_LEDGER).stat().st_size > 0
    ):
        raise RuntimeError(f'Capture completion receipt or raw data is incomplete: {run}')


def read_scan_checkpoint(root, plan, archive_root, routed):
    state = json.loads((root/'scan_state.json').read_text(encoding='utf-8'))
    policy_keys = {'automatic_source_deletion', 'raw_storage', 'acquisition_analysis_order'}
    prior_timing = {k:v for k,v in state['plan'].items() if k not in policy_keys}
    current_timing = {k:v for k,v in plan.items() if k not in policy_keys}
    if prior_timing != current_timing:raise ValueError('Resume plan differs from original')
    if state.get('archive_root') != str(Path(archive_root).resolve()):
        raise ValueError('Resume archive destination differs')
    if state.get('routed_capture', False) != routed:
        raise ValueError('Resume storage routing differs from original')
    return state


def next_routed_cycle(root, plan, archive_root, *, allow_unfired=False, recovery_override=None):
    """Return the first remaining cycle after validating its predecessor receipts."""
    if not root.exists():
        return 1
    if (root/'STOP_REQUESTED').exists() or (root/'SCAN_LOCK').exists():
        raise RuntimeError(f'Scan is stopped or locked: {root}')
    state = read_scan_checkpoint(root, plan, archive_root, True)
    entries = state['cycles']
    pending = len(entries) + 1
    offsets = plan['probe_delay_offsets_ms']
    if len(entries) > len(offsets):
        raise ValueError('Too many recorded cycles for the original plan')
    for index, entry in enumerate(entries, 1):
        offset = offsets[index-1]
        if entry['cycle'] != index or entry['probe_delay_ms'] != offset:
            raise ValueError('Recorded cycle order or delay differs from the original plan')
        run = Path(entry['path'])
        classification = classify_existing(run, allow_unfired=allow_unfired)
        if classification == 'captured':
            report = json.loads((run/'run_report.json').read_text(encoding='utf-8'))
            verify_saved_capture(run, report, plan, offset)
        elif (classification == 'unfired' and index == len(entries)
              and entry.get('capture_status') == 'started'
              and (not entry.get('prior_attempts') or (recovery_override and recovery_override(entry)))):
            pending = index
        else:
            raise RuntimeError(f'Cycle {index} is unavailable or its safe retry was consumed: {run}')
    return pending if pending <= len(offsets) else None


def execute_scan(root, plan, *, capture_fn, resume=False,
                 archive_root=DEFAULT_ARCHIVE_ROOT, select_folder=None, recover_unfired=False,
                 recovery_override=None):
    root=Path(root)
    if recover_unfired and select_folder is None:
        raise ValueError('Automatic unfired recovery requires routed capture')
    if root.exists() and not resume:raise FileExistsError('Use --resume only for the same scan; captures are never retried')
    root.mkdir(parents=True,exist_ok=True)
    lock=root/'SCAN_LOCK';fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.close(fd)
    state=None
    try:
        state_path=root/'scan_state.json'
        if state_path.exists():
            state=read_scan_checkpoint(root, plan, archive_root, select_folder is not None)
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
            classification=classify_existing(run, allow_unfired=recover_unfired) if run is not None else 'new'
            if select_folder is not None and entry and classification == 'new':
                raise RuntimeError(f'Recorded capture is unavailable and is not retriggered: {run}')
            if classification == 'unfired':
                if not resume or (entry.get('prior_attempts') and not (
                    recovery_override and recovery_override(entry))):
                    raise RuntimeError(f'Safe retry already consumed for cycle {i+1}: {run}')
                classification = 'new'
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
                        elif recover_unfired and entry.get('path'):
                            failed = Path(entry['path'])
                            prior = entry.get('prior_attempts', [])
                            override = recovery_override(entry) if prior and recovery_override else None
                            if ((prior and not override)
                                    or classify_existing(failed, allow_unfired=True) != 'unfired'):
                                raise RuntimeError(f'Previous attempt could not be safely replaced: {failed}')
                            if override:
                                entry['recovery_override'] = dict(override, replacement_path=str(run))
                            entry['prior_attempts'] = [*prior, dict(path=str(failed), capture_status='unfired')]
                        entry.update(path=str(run),capture_status='started')
                        atomic_json(state_path,state)
                        return run

                    result=capture_fn(None,plan['trials_per_cycle'],offset,allocate_folder=allocate_folder)
                    if run is None:
                        raise RuntimeError('Capture did not record a storage path')
                if result['status']!='complete':raise RuntimeError('Capture did not complete')
            else:
                result=json.loads((run/'run_report.json').read_text(encoding='utf-8'))
            if recover_unfired:
                verify_saved_capture(run, result, plan, offset)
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
