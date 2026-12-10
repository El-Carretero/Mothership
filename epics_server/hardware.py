"""Disarmed-at-boot controller using the existing serial, DG645 and Manta drivers."""
from collections import deque
from dataclasses import replace
import copy
import json
import queue
import shutil
import threading
import time
from pathlib import Path
from uuid import uuid4

import app_core as core
from dualcam.config import default_config
from dualcam.engine import run_capture, build_plan
from dualcam.dg645 import DG645
from shared_io import atomic_json
from .efento import EfentoBridge
from .hardware_models import HardwareShot, verify_command
from .journal import Journal
from .models import clean
from .monitor import MonitorRuntime


class HardwareProfile:
    def __init__(self, path):
        self.path=Path(path).resolve()
        value=json.loads(self.path.read_text(encoding='utf-8-sig'))
        def resolve(name):
            p=Path(value[name]);return p if p.is_absolute() else self.path.parent/p
        self.monitor_path=resolve('monitor_config')
        self.channels_path=resolve('channels_config')
        if not self.channels_path.is_file():raise ValueError('Commissioned channel settings required')
        self.monitor=json.loads(self.monitor_path.read_text(encoding='utf-8-sig'))
        self.configs=core.load_configs(self.channels_path)
        if [c.index for c in self.configs] != [1,2,3] or self.configs[2].enabled:
            raise ValueError('Exactly CH1 and CH2 must be enabled')
        identities={c['index']:c for c in self.monitor['channels']}
        limits=(230.,530.)
        for i,c in enumerate(self.configs[:2]):
            registered=identities.get(c.index,{})
            if not c.enabled or not c.nex_serial or not c.cpt_serial or c.mfc_channel!=1:
                raise ValueError('Pinned MFC/CPT serials and physical MFC channel 1 required')
            if c.nex_serial!=registered.get('nex_serial') or c.cpt_serial!=registered.get('cpt_serial'):
                raise ValueError('Control and monitor device identities differ')
            if c.flow_unit.upper()!='SCCM':raise ValueError('Commissioned SCCM units required')
            ceiling=min(c.high_pressure_limit,limits[i])
            self.configs[i]=replace(c,nex_port='',cpt_port='',flow_max=min(c.flow_max,1500.),
                scan_max_flow=min(c.scan_max_flow,c.flow_max,1500.),high_pressure_limit=ceiling,
                scan_max_pressure=min(c.scan_max_pressure,ceiling),stale_seconds=min(c.stale_seconds,1.)).validate()
        serials=[x for c in self.configs[:2] for x in (c.nex_serial,c.cpt_serial)]
        if len(set(serials))!=4:raise ValueError('Four distinct physical serial devices required')
        self.capture=default_config()
        self.capture['dg'].update(host=self.monitor['dg645']['host'],port=5025,wiring_profile='dual_valve')
        self.capture['acquisition'].update(fps=50.,duration_s=1.,auto_analyze=False)
        roles=value['camera_roles']
        if set(roles)!= {'nomarski','mach_zehnder'} or set(roles.values())!=set(self.monitor['cameras']) or len(set(roles.values()))!=2:
            raise ValueError('Two distinct registered camera roles required')
        for cam in self.capture['cameras']:
            cam.update(id=roles[cam['role']],pixel_format='Mono12Packed',auto_pack_12bit=False,exposure_us=35.,gain_db=0.)
        self.hold_seconds=60.
        self.tolerance=1.5
        self.operator_url=value.get('operator_url','')

    def capture_config(self, shot, output):
        for target,cfg in zip(shot.targets_mbar,self.configs):
            if not cfg.pressure_min < target < cfg.high_pressure_limit:
                raise ValueError(f'CH{cfg.index}: target must be below {cfg.high_pressure_limit:g} mbar')
        cfg=copy.deepcopy(self.capture);cfg['output_root']=str(output)
        cfg['acquisition'].update(fps=shot.fps,duration_s=shot.duration_s)
        for key in ('valve_delay_ms','valve2_delay_ms','valve_width_ms','valve2_width_ms'):
            cfg['dg'][key]=getattr(shot,key)
        build_plan(cfg)
        return cfg


class HardwareRuntime:
    def __init__(self, root, profile, operator_key, *, engine_factory=core.Engine,
                 monitor_factory=MonitorRuntime, capture=run_capture, dg_factory=DG645):
        self.root=Path(root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.profile=profile;self.operator_key=operator_key
        self.engine_factory=engine_factory;self.monitor_factory=monitor_factory
        self.capture=capture;self.dg_factory=dg_factory
        self.lock=threading.RLock();self.lifecycle=threading.Lock()
        self.closed=threading.Event();self.cancel=threading.Event()
        self.instance=core.InstanceLock(profile.monitor_path.parent/'devices.lock')
        self.journal=Journal(self.root/'commands.sqlite')
        self.commands=queue.Queue(32);self.epoch=0;self.owner=None;self.lease_until=0
        self.armed=False;self.phase='OBSERVING';self.engine=None;self.monitor=None
        self.history=deque(maxlen=1000);self.run=None;self.capture_thread=None
        self.last_error='';self.last_dg=None
        self.efento=EfentoBridge(profile.monitor['efento']) if profile.monitor.get('efento') else None
        self.environment_worker=None
        self.runs_dir=self.root/'hardware-runs';self.runs_dir.mkdir(exist_ok=True)
        for path in self.runs_dir.glob('*/record.json'):
            record=json.loads(path.read_text(encoding='utf-8'))
            if record.get('status')=='running':
                record.update(status='interrupted',error='Restarted; no automatic replay');atomic_json(path,record)
        self._start_monitor()
        if self.efento:
            self.environment_worker=threading.Thread(target=self.efento.run,args=(self.closed,),daemon=True)
            self.environment_worker.start()
        self.worker=threading.Thread(target=self.work,name='Hardware command dispatcher')
        self.watchdog=threading.Thread(target=self.watch,name='Hardware output watchdog')
        self.worker.start();self.watchdog.start()

    def _start_monitor(self):
        self.monitor=self.monitor_factory(self.root/'telemetry',self.profile.monitor_path,acquire_device_lock=False)

    def guard(self, epoch, *, require_armed=True):
        with self.lock:
            if self.closed.is_set() or epoch!=self.epoch or self.cancel.is_set():raise InterruptedError('Invalidated by STOP')
            if not self.owner or time.monotonic()>=self.lease_until:raise PermissionError('Operator lease expired')
            if require_armed and not self.armed:raise PermissionError('Outputs are disarmed')

    def submit(self, raw):
        command=verify_command(raw,self.operator_key)
        with self.lock:
            try:previous,fresh=self.journal.reserve(command)
            except Exception:
                if command.action in ('stop','disarm','release'):self.stop('STOP while command journal unavailable')
                raise
            if not fresh:return previous
            try:
                now=time.monotonic();client=str(command.client)
                if command.action=='stop':
                    self.stop('Operator STOP')
                    return self.journal.update(command.id,'completed','STOP requested; inspect fresh stop confirmation')
                if command.action=='claim':
                    if self.owner and self.owner!=client and now<self.lease_until:raise PermissionError('Another operator owns control')
                    if self.owner and now>=self.lease_until:self.stop('Expired lease')
                    self.owner=client;self.lease_until=now+15
                    return self.journal.update(command.id,'completed','Operator lease acquired')
                if self.owner!=client or now>=self.lease_until:raise PermissionError('Operator lease required')
                if command.action=='renew':
                    self.lease_until=now+15
                    return self.journal.update(command.id,'completed','Lease renewed')
                if command.action=='release':
                    self.stop('Operator released control');self.owner=None
                    return self.journal.update(command.id,'completed','Released; outputs stopping')
                if command.action=='disarm':self.stop('Returning to monitoring')
                if command.action=='arm' and self.armed:raise RuntimeError('Hardware is already armed')
                if self.commands.full():raise RuntimeError('Command queue full')
                self.commands.put_nowait((self.epoch,command))
                return previous
            except Exception as exc:return self.journal.update(command.id,'rejected',str(exc))

    def stop(self, reason):
        with self.lock:
            self.epoch+=1;self.cancel.set();self.armed=False;self.history.clear()
            self.phase='STOPPING' if self.engine else 'OBSERVING'
            if self.engine:self.engine.request('stop_all')
            if self.run and self.run.get('status')=='running':self.run['stop_reason']=reason

    def work(self):
        while not self.closed.is_set():
            try:epoch,command=self.commands.get(timeout=.1)
            except queue.Empty:continue
            try:
                with self.lock:
                    if epoch!=self.epoch:raise InterruptedError('Queued command cancelled')
                    if str(command.client)!=self.owner or time.monotonic()>=self.lease_until:raise PermissionError('Operator lease expired')
                    if self.capture_thread and self.capture_thread.is_alive() and command.action!='disarm':
                        raise RuntimeError('DG/camera operation active; STOP remains available')
                    self.journal.update(command.id,'running')
                    if command.action in ('arm','clear_fault'):self.cancel.clear()
                if command.action=='arm':self.arm(epoch)
                elif command.action=='disarm':self.disarm()
                elif command.action in ('configure_dg','trigger','capture'):
                    self.guard(epoch)
                    config=self.profile.capture_config(command.shot,self.runs_dir)
                    self.start_acquisition(command,epoch,config)
                    continue
                else:
                    with self.lock:
                        self.guard(epoch,require_armed=command.action!='clear_fault')
                        if self.engine is None:raise RuntimeError('Connect the hardware session first')
                        cfg=self.profile.configs[command.channel-1]
                        if command.settings:
                            if command.settings.manual>cfg.flow_max or command.settings.target>=cfg.high_pressure_limit:
                                raise ValueError('Requested value exceeds commissioned channel limit')
                        action='stop' if command.action=='stop_channel' else command.action
                        payload=command.settings.model_dump() if command.settings else {}
                        self.engine.request(action,command.channel,**payload).result(4)
                self.journal.update(command.id,'completed','Command completed; verify device readbacks')
            except Exception as exc:
                if command.action=='arm':
                    self.stop('Hardware arming failed')
                    try:self.disarm()
                    except Exception as cleanup:self.last_error=f'{exc}; cleanup: {cleanup}'
                self.last_error=str(exc)
                self.journal.update(command.id,'rejected',str(exc))

    def arm(self, epoch):
        with self.lifecycle:
            self.guard(epoch,require_armed=False);self.phase='CONNECTING'
            if self.monitor:
                self.monitor.close()
                if any(t.is_alive() for t in self.monitor.workers):raise RuntimeError('Monitor did not release device handles')
                self.monitor=None
            if self.engine is None:
                pressure=self.root/'pressure';pressure.mkdir(exist_ok=True)
                self.engine=self.engine_factory(self.profile.configs,pressure,demo=False)
                for ch in (1,2):
                    self.guard(epoch,require_armed=False)
                    self.engine.request('connect',ch).result(4)
            deadline=time.monotonic()+25
            while time.monotonic()<deadline:
                self.guard(epoch,require_armed=False)
                views=self.engine.snapshot()
                if any(v.get('state')=='FAULT' for v in views.values()):raise RuntimeError('Connection fault; inspect CPT/MFC and clear fault')
                if all(views.get(i,{}).get('state')=='IDLE' and views[i].get('stop_confirmed') for i in (1,2)):break
                time.sleep(.05)
            else:raise TimeoutError('Both MFC channels must confirm 0/OFF and fresh CPT feedback')
            for ch in (1,2):
                self.guard(epoch,require_armed=False)
                self.engine.request('apply',ch,mode='MANUAL',target=0.,manual=0.).result(4)
            with self.lock:
                self.guard(epoch,require_armed=False)
                self.armed=True;self.phase='ARMED';self.last_error='';self.history.clear()

    def disarm(self):
        self.stop('Disarm requested')
        with self.lifecycle:
            if self.capture_thread:
                self.capture_thread.join(25)
                if self.capture_thread.is_alive():raise RuntimeError('Acquisition cleanup pending; device ownership retained')
            if self.engine:
                self.engine.shutdown(timeout=30)
                if not self.engine.closed.is_set():raise RuntimeError('Serial shutdown pending; monitor not resumed')
                if self.engine.close_error:self.last_error=self.engine.close_error
                self.engine=None
            if not self.closed.is_set() and self.monitor is None:self._start_monitor()
            self.phase='OBSERVING'

    def healthy(self, epoch, *, capture_ready=True):
        self.guard(epoch)
        if not self.engine:raise RuntimeError('Hardware session absent')
        if self.engine.store.failed.is_set():raise OSError('Pressure recording unavailable')
        views=self.engine.snapshot()
        for i in (1,2):
            v=views.get(i,{})
            states=('IDLE','RUNNING') if capture_ready else ('IDLE','RUNNING','STARTING','SCANNING')
            if v.get('state') not in states:raise RuntimeError(f'CH{i}: not ready for operation')
            if v.get('pressure') is None or v.get('pressure_age') is None or not 0<=v['pressure_age']<=1:
                raise RuntimeError(f'CH{i}: CPT feedback stale')
            if v.get('flow_actual') is None or v.get('flow_age') is None or not 0<=v['flow_age']<=1.5:
                raise RuntimeError(f'CH{i}: MFC feedback stale')
            if v['pressure']>=self.profile.configs[i-1].high_pressure_limit:raise RuntimeError(f'CH{i}: pressure trip')
        return views

    def trigger_guard(self, epoch, shot):
        self.healthy(epoch)
        now=time.monotonic();start=now-self.profile.hold_seconds
        with self.lock:rows=[r for r in self.history if r[0]>=start]
        if len(rows)<2 or rows[0][0]-start>.3 or now-rows[-1][0]>.3:
            raise RuntimeError('Fresh target-band history required for 60 seconds before trigger')
        if any(b[0]-a[0]>.3 for a,b in zip(rows,rows[1:])):raise RuntimeError('Pressure history has a gap')
        if any(abs(row[i+1]-shot.targets_mbar[i])>self.profile.tolerance for row in rows for i in (0,1)):
            raise RuntimeError('CPT pressure left the requested target band; trigger blocked')
        self.guard(epoch)

    def start_acquisition(self, command, epoch, config):
        self.healthy(epoch)
        if command.action!='configure_dg':self.trigger_guard(epoch,command.shot)
        needed=build_plan(config)['total_frames']*780*580*2+100_000_000
        if shutil.disk_usage(self.root).free<needed:raise OSError('Insufficient capture storage')
        root=self.runs_dir/str(command.id);root.mkdir()
        record=dict(id=str(command.id),name=command.shot.name,action=command.action,status='running',
            created=time.time(),simulated=False,recipe=command.shot.model_dump(),trigger_attempted=False)
        record['pressure_database']=str(getattr(self.engine.store,'db_path',''))
        atomic_json(root/'record.json',record)
        self.run=record
        self.capture_thread=threading.Thread(target=self.acquire,args=(command,epoch,config,root),name='Hardware capture')
        self.capture_thread.start()

    def acquire(self, command, epoch, config, root):
        record=self.run;device=None
        def final_guard():
            self.trigger_guard(epoch,command.shot)
            if record['trigger_attempted']:raise RuntimeError('Second trigger forbidden')
            record['trigger_attempted']=True;record['attempted_at']=time.time()
            atomic_json(root/'record.json',record)
            self.trigger_guard(epoch,command.shot)
        def emit(event):
            if event.get('type')=='experiment':record['capture_path']=event['path']
            if event.get('type')=='progress':record['received_frames']=event.get('current',0)
            if event.get('type')=='state':record['message']=event.get('message','')
        try:
            self.guard(epoch)
            if command.action=='capture':
                config['output_root']=str(root/'images')
                self.capture(config,emit,self.cancel,health_check=lambda:self.healthy(epoch),before_trigger=final_guard)
            else:
                device=self.dg_factory(config['dg']['host'],config['dg']['port']);device.connect()
                self.healthy(epoch)
                record['dg_settings']=device.configure(config['dg']);self.last_dg=record['dg_settings']
                if command.action=='trigger':
                    record['dg_trigger']=device.fire_once(before_trigger=final_guard)
                    record['dg_completion']=device.wait_idle(timeout=5,stop_event=self.cancel)
            record['status']='stopped' if self.cancel.is_set() else 'complete'
        except Exception as exc:
            record.update(status='stopped' if self.cancel.is_set() else 'failed',error=str(exc))
            self.last_error=str(exc);self.stop('DG/camera operation failed')
        finally:
            # Always request zero/OFF, even if reading final metadata fails.
            if command.action!='configure_dg':self.stop('Finite acquisition finished')
            try:
                if device:
                    record['dg_trigger']=getattr(device,'last_trigger',None)
                    device.close()
                if record.get('capture_path'):
                    manifest=Path(record['capture_path'])/'experiment.json'
                    if manifest.is_file():
                        saved=json.loads(manifest.read_text(encoding='utf-8'))
                        for key in ('dg_trigger','dg_completion','captured_frames_by_role','capture_error'):
                            record[key]=saved.get(key)
                        record['capture_status']=saved.get('status')
                        if saved.get('status')!='complete':record['status']='failed'
            except Exception as exc:
                record.update(status='failed',error=f'Final metadata/cleanup: {exc}');self.stop('Cleanup failed')
            record['finished']=time.time()
            try:atomic_json(root/'record.json',clean(record))
            except Exception as exc:record.update(status='failed',error=f'Cannot finalize record: {exc}');self.stop('Record failure')
            self.journal.update(command.id,'completed' if record['status']=='complete' else record['status'],
                record.get('error','Finished; inspect 0/OFF confirmation'),run_id=record['id'])

    def watch(self):
        while not self.closed.wait(.1):
            with self.lock:
                if self.owner and time.monotonic()>=self.lease_until:
                    self.stop('Operator heartbeat lost');self.owner=None
                if self.engine:
                    views=self.engine.snapshot()
                    if self.armed:
                        if any(views.get(i,{}).get('state')=='FAULT' for i in (1,2)):
                            self.last_error='MFC/CPT fault; both outputs stopping';self.stop(self.last_error)
                        else:
                            try:
                                self.healthy(self.epoch,capture_ready=False)
                                if all(views[i]['state'] in ('IDLE','RUNNING') for i in (1,2)):
                                    self.history.append((time.monotonic(),views[1]['pressure'],views[2]['pressure']))
                                else:self.history.clear()
                            except Exception:
                                self.history.clear()
                                if any(views.get(i,{}).get('state') in ('RUNNING','STARTING','SCANNING') for i in (1,2)):
                                    self.stop('Active feedback became invalid')
                    elif all(views.get(i,{}).get('stop_confirmed') for i in (1,2)):
                        self.phase='DISARMED'

    def snapshot(self):
        with self.lock:
            state=self.monitor.snapshot() if self.monitor else dict(channels={},devices={},environment={'enabled':False})
            if self.efento:state['environment']=self.efento.snapshot()
            if self.engine:
                state['channels']={str(i):v for i,v in self.engine.snapshot().items() if i in (1,2)}
                state['events']=self.engine.recent_events()[-12:]
            state.update(time=time.time(),simulated=False,read_only=False,control_capable=True,
                hardware_enabled=self.armed,armed=self.armed,phase=self.phase,mode='hardware_control',prefix='MS:P01:',
                operator_url=self.profile.operator_url,owner=self.owner,
                lease_remaining=max(0,self.lease_until-time.monotonic()) if self.owner else 0,
                run=copy.deepcopy(self.run),fault=self.last_error,dg_readback=self.last_dg,
                limits={str(c.index):{'flow_max':c.flow_max,'pressure_trip':c.high_pressure_limit} for c in self.profile.configs[:2]},
                trigger_hold_seconds=self.profile.hold_seconds,trigger_tolerance_mbar=self.profile.tolerance,
                pressure_history_seconds=min(self.profile.hold_seconds,time.monotonic()-self.history[0][0]) if self.history else 0,
                disk_free=shutil.disk_usage(self.root).free)
            return clean(state)

    def close(self):
        self.stop('Service shutdown');self.closed.set();self.worker.join(35);self.watchdog.join(3)
        self.disarm()
        if self.monitor:self.monitor.close()
        if self.environment_worker:self.environment_worker.join(3)
        self.journal.close();self.instance.close()
