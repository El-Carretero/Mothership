import json
import queue
import threading
import time
from concurrent.futures import Future, ProcessPoolExecutor
from pathlib import Path
from uuid import uuid4
import multiprocessing
import shutil
import app_core
from shared_io import atomic_json
from integrated.sequence import PressurePreparation
from temporal_v162 import run_continuous
from .models import Command, clean
from .journal import Journal
from .simulation import SimRig
from .analysis_worker import analyze_run


class GuardedEngine:
    """Fence legacy sequence requests against STOP and operator-lease expiry."""
    def __init__(self, runtime, epoch): self.runtime, self.epoch = runtime, epoch
    def __getattr__(self, name): return getattr(self.runtime.engine, name)
    def request(self, action, channel=None, **payload):
        result = Future()
        try:
            with self.runtime.lock:
                if action != 'stop_all': self.runtime.guard(self.epoch)
                value = self.runtime.engine.request(action, channel, **payload).result(3)
                result.set_result(value)
        except Exception as exc: result.set_exception(exc)
        return result


class Runtime:
    def __init__(self, root, *, simulate, lease_seconds=15):
        if simulate is not True: raise ValueError('Hardware is disabled in this build. --simulate is required.')
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.instance = app_core.InstanceLock(self.root/'server.lock')
        self.lock = threading.RLock()
        self.journal = Journal(self.root/'commands.sqlite')
        self.commands = queue.Queue(64)
        self.closed = threading.Event()
        self.cancel = threading.Event()
        self.epoch = 0
        self.owner = None
        self.lease_until = 0
        self.lease_seconds = lease_seconds
        self.run = None
        self.run_thread = None
        self.active_cycle = None
        self.fault = ''
        self.analysis_jobs = {}
        self.analysis_pool = ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context('spawn'))
        self.runs_dir = self.root/'runs'
        self.runs_dir.mkdir(exist_ok=True)
        for path in self.runs_dir.glob('*/manifest.json'):
            manifest = json.loads(path.read_text(encoding='utf-8'))
            if manifest['status'] not in ('complete', 'failed', 'stopped', 'interrupted'):
                manifest.update(status='interrupted', phase='INTERRUPTED', error='Restarted; no automatic retry')
                atomic_json(path, manifest)
        configs = [app_core.ChannelConfig(index=i, name=f'CH{i}', mfc_channel=i,
            enabled=i<3, pressure_label='mbar (simulated)', flow_unit='sccm (simulated)',
            scan_max_flow=100, scan_step=50, scan_dwell=.5, scan_hold=.2, scan_window=.5,
            scan_timeout=15, scan_std=5, scan_slope=10, scan_mean_delta=5) for i in (1,2,3)]
        pressure_root = self.root/'pressure'
        pressure_root.mkdir(exist_ok=True)
        self.engine = app_core.Engine(configs, pressure_root, demo=True)
        self.worker = threading.Thread(target=self.work, name='IOC command dispatcher')
        self.watchdog = threading.Thread(target=self.watch, name='Operator watchdog')
        self.worker.start()
        self.watchdog.start()

    def guard(self, epoch):
        if epoch != self.epoch or self.cancel.is_set(): raise InterruptedError('Command invalidated by STOP')
        if self.owner is None or time.monotonic() >= self.lease_until: raise PermissionError('Operator lease required')

    def submit(self, raw):
        command = Command.model_validate(raw)
        with self.lock:
            try:
                previous, fresh = self.journal.reserve(command)
            except Exception:
                # A full/unavailable command database must not prevent STOP.
                if command.action == 'stop': self.stop('STOP while command journal unavailable')
                raise
            if not fresh: return previous
            try:
                now = time.monotonic()
                client = str(command.client)
                if command.action == 'stop':
                    self.stop('Operator STOP')
                    return self.journal.update(command.id, 'completed', 'STOP accepted; inspect stop_confirmed for physical output state')
                if command.action == 'claim':
                    if self.owner and self.owner != client and now < self.lease_until:
                        raise PermissionError('Another operator owns the controls')
                    if self.owner and now >= self.lease_until: self.stop('Expired lease before new claim')
                    self.owner, self.lease_until = client, now+self.lease_seconds
                    return self.journal.update(command.id, 'completed', 'Operator lease acquired')
                if self.owner != client or now >= self.lease_until: raise PermissionError('Operator lease required')
                if command.action == 'renew':
                    self.lease_until = now+self.lease_seconds
                    return self.journal.update(command.id, 'completed', 'Lease renewed')
                if command.action == 'release':
                    self.stop('Operator released control')
                    self.owner = None
                    return self.journal.update(command.id, 'completed', 'Released; outputs stopping')
                if self.commands.full(): raise RuntimeError('Command queue is full')
                self.commands.put_nowait((self.epoch, command))
                return previous
            except Exception as exc:
                return self.journal.update(command.id, 'rejected', str(exc))

    def stop(self, reason):
        with self.lock:
            self.epoch += 1
            self.cancel.set()
            self.engine.request('stop_all')
            if self.active_cycle and self.active_cycle.exists():
                try: (self.active_cycle/'STOP_REQUESTED').touch()
                except OSError as exc:
                    if self.run: self.run['stop_marker_error'] = str(exc)
            if self.run and self.run['status'] == 'running':
                self.run.update(phase='STOPPING', stop_reason=reason)
            # New commands need a fresh explicit user action; existing queued work is fenced.

    def work(self):
        while not self.closed.is_set():
            try: epoch, command = self.commands.get(timeout=.1)
            except queue.Empty: continue
            try:
                with self.lock:
                    if epoch != self.epoch: raise InterruptedError('Queued command cancelled by STOP')
                    if str(command.client) != self.owner or time.monotonic() >= self.lease_until:
                        raise PermissionError('Operator lease expired')
                    active = self.run_thread is not None and self.run_thread.is_alive()
                    allowed = {'analyze', 'fault'}
                    if active and not self.run['pressure_control']:
                        allowed.update(('apply', 'start', 'clear_fault'))
                    if active and command.action not in allowed:
                        raise RuntimeError('Experiment owns the devices; stop it first')
                    if not active: self.cancel.clear()
                    self.journal.update(command.id, 'running')
                    if command.action == 'run':
                        self.start_run(command, epoch)
                        continue
                    if command.action == 'analyze':
                        self.start_analysis(command)
                        continue
                    if command.action == 'fault':
                        if command.fault in ('camera loss', 'disk failure', 'trigger uncertain'):
                            if active: raise ValueError('Set camera/storage/trigger injection before a run')
                            self.fault = command.fault
                        else:
                            self.fault = ''
                            self.engine.request('demo_fault', command.channel, kind=command.fault).result(3)
                    else:
                        payload = command.settings.model_dump() if command.settings else {}
                        self.engine.request(command.action, command.channel, **payload).result(3)
                    self.journal.update(command.id, 'completed', 'Command applied; readbacks report device state')
            except Exception as exc:
                self.journal.update(command.id, 'rejected', str(exc))

    def watch(self):
        while not self.closed.wait(.1):
            with self.lock:
                if self.owner and time.monotonic() >= self.lease_until:
                    self.stop('Operator heartbeat lost')
                    self.owner = None

    def start_run(self, command, epoch):
        recipe = command.recipe
        states = self.engine.snapshot()
        if recipe.pressure_control and not all(states.get(i, {}).get('state') == 'IDLE' and states[i]['stop_confirmed'] for i in (1,2)):
            raise ValueError('Both pressure channels must be connected, IDLE and stop-confirmed')
        if not recipe.pressure_control and not all(states.get(i, {}).get('state') in ('IDLE','RUNNING') for i in (1,2)):
            raise ValueError('Independent capture requires healthy connected pressure monitoring')
        run_id = str(uuid4())
        root = self.runs_dir/run_id
        root.mkdir()
        atomic_json(root/'recipe.json', recipe.model_dump(mode='json'))
        plan = recipe.plan()
        needed = len(recipe.pressure_targets_mbar)*recipe.cycles*plan['expected_frames_per_camera']*2*(128*96*3//2+2048)
        if shutil.disk_usage(root).free < needed+100_000_000: raise OSError('Insufficient simulation capture disk space')
        self.run = dict(id=run_id, name=recipe.name, revision=recipe.revision(), status='running',
            phase='PREPARING', simulated=True, created=time.time(), plan=plan,
            pressure_control=recipe.pressure_control, completed_cycles=0,
            total_cycles=recipe.cycles*len(recipe.pressure_targets_mbar), received={},
            valve_triggered=False, frame_shape=[96,128], data_path=str(root), command_id=str(command.id))
        atomic_json(root/'manifest.json', self.run)
        self.journal.update(command.id, 'running', 'Experiment started', run_id=run_id)
        self.run_thread = threading.Thread(target=self.acquire, args=(command, epoch, root), name='Experiment sequence')
        self.run_thread.start()

    def progress(self, **fields):
        with self.lock:
            if self.run: self.run.update(**fields)

    def acquire(self, command, epoch, root):
        recipe = command.recipe
        proxy = GuardedEngine(self, epoch)
        prep = None
        failure = None
        try:
            for number, target in enumerate(recipe.pressure_targets_mbar, 1):
                condition = root/f'condition-{number:03d}'
                condition.mkdir()
                if recipe.pressure_control:
                    prep = PressurePreparation(recipe.model_dump(), list(target), proxy, condition, root/'STOP_REQUESTED', self.cancel)
                    self.progress(phase='PRESSURE_SETTLE', condition=number, target=list(target))
                    prep.begin(reconnect=False)
                for index, offset in enumerate(recipe.plan()['probe_delay_offsets_ms'], 1):
                    with self.lock:
                        self.guard(epoch)
                        self.active_cycle = condition/f'cycle-{index:03d}'
                        self.run.update(phase='REFERENCE', cycle=index, received={}, valve_triggered=False)
                    if prep and index > 1: prep.wait_band(recipe.recover_seconds)
                    rig = SimRig(self.cancel, self.fault, self.progress)
                    rig.dg.trials = recipe.trials
                    def healthy():
                        with self.lock: self.guard(epoch)
                        if prep: prep.check(active=True)
                        else:
                            for channel in self.engine.snapshot().values():
                                if channel['enabled'] and (channel['state'] == 'FAULT' or channel['pressure'] is None):
                                    raise RuntimeError('Pressure monitoring invalid during independent capture')
                    report = run_continuous.execute(self.active_cycle, {'cameras':[], 'dg':{}}, rig.dg,
                        pair_factory=rig.pair, writer_factory=rig.writer, trial_count=recipe.trials, probe_delay_ms=offset,
                        reference_seconds=recipe.reference_seconds, check_pressure=healthy,
                        before_valves=prep.verify_before_valves if prep else healthy)
                    self.progress(completed_cycles=self.run['completed_cycles']+1, saved=report['saved'])
                    atomic_json(root/'manifest.json', clean(self.run))
                if prep and not prep.stop(): raise RuntimeError('Pressure stop not confirmed')
            terminal_status = 'complete'
            final_message = 'All cycles captured and finalized'
        except Exception as exc:
            failure = str(exc)
            terminal_status = 'stopped' if self.cancel.is_set() else 'failed'
            final_message = failure
            self.progress(error=failure)
        finally:
            if failure:
                self.engine.request('stop_all').result(3)
            with self.lock:
                if self.active_cycle and (self.active_cycle/'run_report.json').exists():
                    report = json.loads((self.active_cycle/'run_report.json').read_text(encoding='utf-8'))
                    self.run['finite_burst_may_continue_after_failure'] = report.get('finite_burst_may_continue_after_failure',False)
                self.active_cycle = None
                self.run['finished'] = time.time()
                self.run.update(status=terminal_status, phase=terminal_status.upper())
                try:
                    atomic_json(root/'manifest.json', clean(self.run))
                except OSError as exc:
                    terminal_status = 'failed'
                    final_message = f'Cannot finalize experiment manifest: {exc}'
                    self.run.update(status='failed',phase='FAILED',error=final_message)
                self.journal.update(command.id, 'completed' if terminal_status == 'complete' else terminal_status,
                    final_message, run_id=self.run['id'])

    def start_analysis(self, command):
        root = self.runs_dir/str(command.run_id)
        if not (root/'manifest.json').is_file(): raise ValueError('Unknown experiment')
        manifest = json.loads((root/'manifest.json').read_text(encoding='utf-8'))
        if manifest['status'] == 'running': raise ValueError('Wait for capture to finish')
        if any(not job.done() for job in self.analysis_jobs.values()): raise ValueError('Analysis worker busy')
        revision = str(command.id)
        future = self.analysis_pool.submit(analyze_run, str(root), revision)
        self.analysis_jobs[revision] = future
        def finished(job):
            try: self.journal.update(command.id, 'completed', 'Representative-frame analysis saved', **job.result())
            except Exception as exc: self.journal.update(command.id, 'failed', str(exc))
        future.add_done_callback(finished)

    def snapshot(self):
        with self.lock:
            channels = self.engine.snapshot()
            return clean(dict(simulated=True, hardware_enabled=False, time=time.time(),
                owner=self.owner, lease_remaining=max(0,self.lease_until-time.monotonic()) if self.owner else 0,
                channels={i:channels.get(i,{}) for i in (1,2)}, run=dict(self.run) if self.run else None,
                fault=self.fault, events=self.engine.recent_events()[-12:],
                analysis_busy=any(not job.done() for job in self.analysis_jobs.values()),
                disk_free=shutil.disk_usage(self.root).free))

    def close(self):
        self.stop('Service shutdown')
        self.closed.set()
        self.worker.join(5)
        self.watchdog.join(2)
        if self.run_thread: self.run_thread.join(20)
        self.engine.shutdown()
        self.analysis_pool.shutdown(wait=True, cancel_futures=True)
        self.journal.close()
        self.instance.close()
