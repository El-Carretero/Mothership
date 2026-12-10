"""One pressure-confirmed DG event, two finite camera captures, and CPT recovery recording."""
import argparse
import json
from pathlib import Path
import socket
import threading
import time
from pressure_trial import configs_for_trial
from pressure_approach import PressureApproach
from mfc_pair_scan import core,atomic_json
from dualcam.config import default_config
from dualcam.engine import run_capture,build_plan
from dualcam.storage import load_manifest,read_image,pixel_checksum


def camera_config(output):
    cfg=default_config();cfg.update(backend='hardware',output_root=str(output))
    cfg['dg'].update(host='169.254.162.187',port=5025,wiring_profile='dual_valve',
        valve_delay_ms=50.,valve2_delay_ms=50.,valve_width_ms=100.,valve2_width_ms=100.)
    cfg['acquisition'].update(mode='continuous',fps=50.,duration_s=1.,auto_analyze=False,file_format='TIFF')
    # Preserve the roles in the repository's current Temporal configuration.
    for cam,cid in zip(cfg['cameras'],('DEV_000F314F2871','DEV_000F314F18CA')):
        cam.update(id=cid,exposure_us=35.,gain_db=0.,pixel_format='Mono12Packed',auto_pack_12bit=False)
    return cfg


class FullSystemTrial(PressureApproach):
    def __init__(self,configs,output,*,capture=run_capture,recovery_seconds=30.,recovery_timeout=180.,**kw):
        super().__init__(configs,output,**kw)
        self.capture=capture;self.cancel=threading.Event();self.recovery_seconds=recovery_seconds
        self.recovery_timeout=recovery_timeout;self.attempted=False
        self.capture_config=camera_config(self.output/'images')
        self.report.update(full_system_passed=False,trigger_attempted=False,
            capture_config=self.capture_config,capture_plan=build_plan(self.capture_config))

    def health(self):
        if (self.output/'STOP').exists():self.cancel.set();raise core.ControlError('User STOP')
        self.guard(active=True)

    def trigger_guard(self):
        self.health()
        observed={}
        for i,ch in enumerate((1,2)):
            p=self.engine.channels[ch].latest.read();now=time.monotonic()
            if p is None or not 0<=now-p.mono<=self.configs[i].stale_seconds or abs(p.value-self.targets[i])>1.5:
                raise core.ControlError('CPT target-band check failed immediately before DG trigger')
            observed[str(ch)]={'pressure':p.value,'mono':p.mono,'age':now-p.mono}
        if self.attempted:raise core.ControlError('Second trigger attempt forbidden')
        self.attempted=True;self.report['trigger_attempted']=True
        self.report['trigger_guard']={'mono':time.monotonic(),'channels':observed}
        atomic_json(self.output/'TRIGGER_ATTEMPT.json',self.report['trigger_guard'])
        self.health()
        for i,ch in enumerate((1,2)):
            p=self.engine.channels[ch].latest.read()
            if p is None or abs(p.value-self.targets[i])>1.5:
                raise core.ControlError('CPT target band changed while persisting the trigger journal')

    def hold(self):
        if not super().hold():return False
        self.report['pretrigger_hold_finished_mono']=time.monotonic()
        self.health()
        def emit(event):
            if event.get('type')=='experiment':self.report['capture_path']=event['path']
            if event.get('type')=='state':self.progress('capture',force=True,message=event.get('message'))
        path=self.capture(self.capture_config,emit,self.cancel,health_check=self.health,before_trigger=self.trigger_guard)
        manifest=load_manifest(path)
        if manifest['status']!='complete' or not manifest.get('reference_sequence_validated'):
            raise core.ControlError('Camera capture incomplete')
        self.report.update(capture_path=str(path),capture_counts=manifest['captured_frames_by_role'],
            dg_trigger=manifest.get('dg_trigger'),dg_completion=manifest.get('dg_completion'),
            dg_commands=1,camera_commands=2,capture_completed_mono=time.monotonic())
        self.progress('capture_complete',force=True,frames=self.report['capture_counts'])
        start=time.monotonic();stable=None
        while time.monotonic()-start<self.recovery_timeout:
            self.health();now=time.monotonic()
            good=True
            for i,ch in enumerate((1,2)):
                p=self.engine.channels[ch].latest.read()
                good=good and p is not None and abs(p.value-self.targets[i])<=1.5
            stable=(now if stable is None else stable) if good else None
            self.progress('pressure_recovery',elapsed_after_capture_s=now-start,within_target_band=bool(good))
            if stable is not None and now-stable>=self.recovery_seconds:
                self.report.update(pressure_recovered=True,recovery_confirmed_mono=now,
                    recovery_confirmation_seconds=self.recovery_seconds)
                return True
            time.sleep(.05)
        raise core.ControlError('CPT pressures did not recover within the bounded post-trigger observation')

    def run(self):
        result=super().run()
        if result['status']=='completed':
            try:
                path=Path(result['capture_path']);manifest=load_manifest(path)
                for shot in manifest['shots']:
                    image=read_image(path/shot['raw_path'])
                    if pixel_checksum(image)!=shot['sha256_pixels']:raise ValueError('Saved image checksum mismatch')
                result['saved_images_verified']=len(manifest['shots'])
                result['full_system_passed']=bool(result['hold_passed'] and result.get('pressure_recovered')
                    and result['stop_confirmed_both'] and result['engine_closed'])
            except Exception as exc:
                result['status']='image_verification_failed';result['errors'].append(str(exc))
        atomic_json(self.output/'result.json',result);atomic_json(self.output/'summary.json',result)
        return result


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--execute-hardware',action='store_true')
    args=parser.parse_args();cfg=configs_for_trial(args.config)
    trial=FullSystemTrial(cfg,args.output,initial=(150.,550.))
    if not args.execute_hardware:
        print(json.dumps(trial.report['capture_plan']));return 0
    for port in (8765,6064):
        with socket.socket() as probe:
            probe.settimeout(2)
            if probe.connect_ex(('127.0.0.1',port))==0:raise RuntimeError('Read-only monitor still running')
    # SDK enumeration is read-only; fail before opening MFCs if either camera is unavailable.
    from dualcam.cameras import enumerate_cameras,MantaPair
    found={c['id'] for c in enumerate_cameras(probe_features=True)}
    if not {c['id'] for c in trial.capture_config['cameras']}<=found:raise RuntimeError('Both Manta cameras must be accessible before pressure control')
    # Verify hardware acquisition-start gating while both MFCs are still OFF.
    with MantaPair(trial.capture_config['cameras'],50.,51) as pair:
        pair.arm();pair.verify_waiting_for_trigger()
    print('BOTH_CAMERAS_READY_NO_TRIGGER_SENT',flush=True)
    result=trial.run();print(json.dumps({k:result.get(k) for k in ['status','full_system_passed','errors','stop_errors','capture_path']}))
    return 0 if result['full_system_passed'] else 1


if __name__=='__main__':raise SystemExit(main())
