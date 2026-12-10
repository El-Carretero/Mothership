"""One camera arm/start spanning reference and all configured valve trials.

Nominal 60 Hz is the selected analysis time axis. Original camera timestamps
remain unchanged. No hardware is accessed without --execute.
"""
from pathlib import Path
from copy import deepcopy
import json,math,os,queue,threading,time,traceback

from .archive_storage import atomic_json
from .dg_separated import synchronize_valve_timing
from .packed_storage import FRAME_LEDGER, PACKED_FILE, PACKED_HEIGHT, PACKED_WIDTH, PackedWriter
from .shared import MeasuredQueue,stamp
from .split_packed_storage import SplitPackedWriter

FPS=60
DEFAULT_REFERENCE_SECONDS=60.
REFERENCE_FRAMES=3600
TRIAL_COUNT=50
PERIOD_S=2.1
VALVE_HANDOFF_ALLOWANCE_S = 1.0
FRAME_COUNT=9961  # 60 s reference + 105 s experiment + 1 s acquisition-only tail.
IDS={'nomarski':'DEV_000F314F2871','mach_zehnder':'DEV_000F314F18CA'}
TIMING=dict(camera_delay_ms=0.,valve_delay_ms=1000.,valve_width_ms=100.,camera_width_us=20.,
    camera_amplitude_v=5.,valve_amplitude_v=5.,camera_offset_v=0.,valve_offset_v=0.)

def config_for_ids(cfg,probe_delay_ms=0.):
    cfg=deepcopy(cfg);by_id={c['id']:c for c in cfg['cameras']}
    if len(by_id)!=2 or set(by_id)!=set(IDS.values()):raise ValueError('Expected the two physical Manta IDs')
    cfg['cameras']=[dict(by_id[cid],role=role,pixel_format='Mono12Packed',exposure_us=35.,gain_db=0.,auto_pack_12bit=False) for role,cid in IDS.items()]
    cfg['dg'] = synchronize_valve_timing(dict(cfg['dg'], **timing_for_offset(probe_delay_ms)))
    cfg['acquisition'].update(fps=FPS)
    return cfg

def timing_for_offset(probe_delay_ms):
    probe_delay_ms=float(probe_delay_ms)
    if not (0<=probe_delay_ms<=16.6):raise ValueError('probe_delay_ms must be in 0..16.6')
    timing=dict(TIMING);timing['valve_delay_ms']=1000.-probe_delay_ms
    return timing

def frames_for_reference(reference_seconds):
    if not math.isfinite(reference_seconds) or reference_seconds < 1 / FPS:
        raise ValueError('Reference time must be at least one camera frame')
    return round(reference_seconds * FPS)

def frames_for_trials(trial_count, reference_seconds=DEFAULT_REFERENCE_SECONDS):
    if type(trial_count) is not int or not 1<=trial_count<=100:raise ValueError('trial_count must be 1..100')
    return frames_for_reference(reference_seconds)+round((trial_count*PERIOD_S+1.)*FPS)+1

def plan(trial_count=TRIAL_COUNT,probe_delay_ms=0.,reference_seconds=DEFAULT_REFERENCE_SECONDS,*,reference_frames=None):
    timing=timing_for_offset(probe_delay_ms)
    if reference_frames is None:
        reference_frames=frames_for_reference(reference_seconds)
    return dict(version='1.5.1',fps=FPS,time_axis='frame_index / 60 (user-selected nominal assumption)',
        camera_ids=IDS,reference_frames=reference_frames,reference_nominal_s=reference_seconds,
        camera_configurations=1,camera_arms=1,camera_start_events=1,
        dg_master_commands=2,valve_burst_count=trial_count,cycle_period_s=PERIOD_S,
        probe_delay_ms=float(probe_delay_ms),valve_delay_ms=timing["valve_delay_ms"],
        delay_sign="positive probe delay advances valve opening relative to camera timeline",
        pre_wait_s=1.,valve_width_s=.1,recovery_s=1.,expected_frames_per_camera=frames_for_trials(trial_count,reference_seconds),
        acquisition_only_tail_s=1.,save_queue_capacity=1024,automatic_retries=0,
        raw_pixel_format='Mono12Packed',analysis_deferred=True,
        reference_to_valve_handoff=f'PC schedules second master command near +{reference_seconds:g} s; DG schedules the finite valve pulse burst',
        inactive_outputs='equal paired delays request zero width; electrical suppression not yet measured',
        pulse_edge_accuracy_verified=False,analysis_reference_policy='MZ overlapping local Fourier; C1/A/B matching; causal pre-valve reference refresh',
        mz_background_rectangles_xyxy=[[288,28,704,56],[80,420,180,500],[640,420,720,500]])

def execute(root,cfg,dg,pair_factory=None,clock=time.monotonic,sleep=time.sleep,
            frame_count=None,reference_frames=None,reference_seconds=DEFAULT_REFERENCE_SECONDS,prepare_margin=10.,
            trial_count=TRIAL_COUNT,probe_delay_ms=0.,*,check_pressure=None,before_valves=None,spool_dir=None,prepare_valves=None,writer_factory=None):
    timing=dict(cfg.get('dg', {}), **timing_for_offset(probe_delay_ms))
    capture_plan=plan(trial_count,probe_delay_ms,reference_seconds,reference_frames=reference_frames)
    frame_count=capture_plan['expected_frames_per_camera'] if frame_count is None else frame_count
    reference_frames=capture_plan['reference_frames']
    pair_options = {}
    if pair_factory is None:
        from dualcam.cameras import MantaPair
        pair_factory=MantaPair
        pair_options['native_packed_shape'] = (PACKED_HEIGHT, PACKED_WIDTH)
    root.mkdir(parents=True,exist_ok=False)
    (root/'ATTEMPT_STARTED.txt').write_text(stamp()+'\nNo automatic retry.\n')
    (root/'continuous').mkdir()
    report=dict(plan=capture_plan,status='preparing',config=cfg,started=stamp(),hardware_output_edges_measured=False)
    report['raw_storage'] = dict(format='Mono12Packed', file=PACKED_FILE, ledger=FRAME_LEDGER,
                                 size_bytes=None, finalized=False)
    if writer_factory is not None and spool_dir is not None:
        raise ValueError('Custom writer and split spool cannot be combined')
    spool = (writer_factory or PackedWriter)(root) if spool_dir is None else SplitPackedWriter(root, spool_dir)
    if spool_dir is not None:
        report['raw_storage']['capture_spool'] = str(spool.scratch)
        report['raw_storage']['frame_order'] = 'camera_role_then_index'
    counts=dict.fromkeys(IDS,0);errors=[];stop=threading.Event();done=threading.Event()
    pair=None;writer=None;failure=None;opened=False
    def health():
        if (root/'STOP_REQUESTED').exists():raise InterruptedError('STOP_REQUESTED; no further master trigger')
        if errors:raise RuntimeError(errors[0])
        if pair is not None:pair.check_errors()
        if check_pressure is not None:
            check_pressure()
    def ledger(name):
        with (root/('attempt_'+name+'.json')).open('x',encoding='utf-8') as f:
            json.dump(dict(stage=name,created=stamp(),automatic_retry=False),f);f.flush();os.fsync(f.fileno())
    def save(frame):
        role=frame['role'];idx=int(frame['index'])
        if idx!=counts[role]:raise RuntimeError('Storage index gap')
        if idx>=frame_count:raise RuntimeError('Unexpected frame after the requested capture')
        spool.save(frame, dict(camera_id=IDS[role],nominal_time_s=idx/FPS,time_basis='nominal_60Hz',
                              phase='reference' if idx<reference_frames else 'experiment_or_tail'))
        counts[role]+=1
    def consume():
        try:
            while not stop.is_set() and sum(counts.values())<2*frame_count:
                try:save(pair.get(timeout=.1))
                except queue.Empty:continue
        except BaseException:errors.append(traceback.format_exc());stop.set()
        finally:done.set()
    try:
        health();report['dg_identity']=dg.connect()
        report['camera_event_config']=dg.configure_camera_start(timing)
        pair=pair_factory(cfg['cameras'],FPS,frame_count,queue_size=1024,**pair_options);pair._queue=MeasuredQueue(1024)
        pair.__enter__();opened=True;pair.arm(quiet_seconds=.25)
        writer=threading.Thread(target=consume,name='continuous-packed-writer');writer.start()
        def start_guard():
            health();pair.verify_waiting_for_trigger();ledger('camera_start');health();pair.verify_waiting_for_trigger()
        report['camera_start']=dg.fire_once(before_trigger=start_guard)
        start=report['camera_start']['sent_monotonic']
        print('CAMERAS_STARTED_BY_DG '+json.dumps(report['camera_start']),flush=True)
        report['camera_event_completion']=dg.wait_idle(5)
        # Camera streaming continues while the DG alone is configured once.
        report['valve_event_config']=dg.configure_valves(timing)
        report['status']='reference';atomic_json(root/'run_report.json',report)
        target=start+reference_seconds
        report['valve_handoff_allowance_s'] = VALVE_HANDOFF_ALLOWANCE_S
        next_reference_log=clock()
        while clock()<target-prepare_margin:
            health()
            if clock()>=next_reference_log:
                print('REFERENCE '+json.dumps(dict(saved=counts,elapsed_s=clock()-start)),flush=True)
                next_reference_log=clock()+10
            sleep(min(.05,max(0,target-prepare_margin-clock())))
        handoff = report['valve_handoff_metrics'] = {}
        health()
        marker_started = clock()
        ledger('valves')
        handoff['ledger_write_s'] = clock()-marker_started
        handoff['ledger_completed_after_camera_start_s'] = clock()-start
        def refresh_pressure(label):
            if prepare_valves is not None:
                health()
                checked = clock()
                prepare_valves()
                handoff[label] = clock()-checked

        refresh_pressure('early_pressure_refresh_s')
        def valve_guard():
            handoff['dg_verified_after_camera_start_s'] = clock()-start
            health()
            mid_reference_refresh = False
            while clock()<target:
                health()
                if (prepare_valves is not None and not mid_reference_refresh
                        and 1.5 < target-clock() <= 3.0):
                    refresh_pressure('late_pressure_refresh_s')
                    mid_reference_refresh = True
                sleep(min(.005,max(0,target-clock())))
            health()
            if clock()-target>VALVE_HANDOFF_ALLOWANCE_S:raise TimeoutError('Valve start missed nominal target by >1 s; no valve burst')
            while any(counts[r]<reference_frames for r in IDS):
                health()
                if clock()-target>VALVE_HANDOFF_ALLOWANCE_S:
                    raise RuntimeError('Reference not written to packed storage before valve trigger')
                sleep(.005)
            handoff['references_ready_after_camera_start_s'] = clock()-start
            health()
            pressure_check_started = clock()
            if before_valves is not None:
                report['pressure_before_valve_mbar'] = before_valves()
            handoff['pressure_check_s'] = clock()-pressure_check_started
            health()
            handoff['guard_completed_after_camera_start_s'] = clock()-start
            if clock()-target>VALVE_HANDOFF_ALLOWANCE_S:
                raise TimeoutError('Final valve guard missed nominal target by >1 s; no valve burst')
        report['valve_start']=dg.fire_once(before_trigger=valve_guard)
        origin=report['valve_start']['sent_monotonic']-start
        print('VALVE_BURST_STARTED '+json.dumps(report['valve_start']),flush=True)
        report['valve_origin_nominal_s']=origin
        report['handoff_lateness_host_s']=origin-reference_seconds
        first=timing['valve_delay_ms']/1000.;width=timing['valve_width_ms']/1000.
        report['valve_schedule']=[dict(trial=i+1,open_nominal_s=origin+first+i*PERIOD_S,close_nominal_s=origin+first+width+i*PERIOD_S) for i in range(trial_count)]
        report['status']='experiment';atomic_json(root/'run_report.json',report)
        deadline=start+(frame_count-1)/FPS+15;next_log=clock()
        while not done.wait(.05):
            health()
            if clock()>deadline:raise TimeoutError('Capture frame deadline')
            if clock()>=next_log:
                print('CAPTURE '+json.dumps(dict(saved=counts,elapsed_s=clock()-start,queue=pair._queue.qsize())),flush=True)
                next_log=clock()+10
        health()
        if any(counts[r]!=frame_count for r in IDS):raise RuntimeError('Incomplete acquisition')
        report['valve_completion']=dg.wait_idle(5)
        dg.disarm_idle();report['status']='complete'
    except BaseException as exc:
        failure=exc;report.update(status='failed',error=str(exc),traceback=traceback.format_exc())
    finally:
        stop.set()
        if pair is not None:
            try:pair.stop()
            except Exception as exc:errors.append('Camera stop: '+repr(exc))
        if writer is not None:writer.join(timeout=15)
        if writer is not None and writer.is_alive():errors.append('Writer failed to stop; process must not be reused')
        elif pair is not None and not errors:
            try:
                for frame in pair.drain_pending():save(frame)
            except Exception:errors.append(traceback.format_exc())
        if pair is not None:
            if opened:
                try:pair.__exit__(None,None,None)
                except Exception as exc:errors.append('Camera close: '+repr(exc))
            report.update(camera_info=pair.info,camera_health=pair.health(),queue_high_water=pair._queue.high_water)
            errors.extend(pair.health()['errors'])
        if writer is None or not writer.is_alive():
            try:
                spool.close()
                report['raw_storage'].update(size_bytes=spool.offset, finalized=spool_dir is None)
            except Exception as exc:
                errors.append('Packed storage finalization: '+repr(exc))
        # Never change a running valve cycle. An already-started finite burst
        # can continue after a camera/cancel error; preserve that fact.
        report['dg_last_trigger']=deepcopy(dg.last_trigger)
        report['finite_burst_may_continue_after_failure']=bool(failure and dg.valve_trigger)
        report['dg_disarmed_before_any_valve_trigger']=False
        if dg.connected and not dg.valve_trigger:
            try:
                # The completed camera event's END_OF_DELAY is read-to-clear.
                # Reuse its receipt and let disarm_idle check current BUSY.
                if report.get('camera_event_completion', {}).get('idle') is not True:
                    dg.wait_idle(5)
                dg.disarm_idle()
                report['dg_disarmed_before_any_valve_trigger']=True
            except Exception as exc:errors.append('DG cleanup: '+repr(exc))
        report['dg_trace']=list(dg.trace)
        try:dg.close()
        except Exception as exc:errors.append('DG close: '+repr(exc))
        if spool_dir is not None and not any(
                item.startswith(('Packed storage finalization:', 'Writer failed to stop')) for item in errors):
            try:
                spool.publish()
                report['raw_storage']['finalized'] = True
            except Exception as exc:
                errors.append('Packed storage publish: '+repr(exc))
        report.update(saved=counts,errors=errors,finished=stamp(),original_timestamps_preserved=True)
        if errors:report['status']='failed'
        atomic_json(root/'run_report.json',report)
        if spool_dir is not None and report['raw_storage']['finalized']:
            try:
                spool.remove_redundant_scratch()
            except OSError as exc:
                print(f'SCRATCH_CLEANUP_WARNING {spool.scratch}: {exc}', flush=True)
    if failure:raise failure
    if errors:raise RuntimeError('; '.join(errors))
    return report
