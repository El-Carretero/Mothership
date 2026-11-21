"""Offline MZ analysis: independently choose a reference using confirmed A/B.

No acquisition or instrument API is imported. Raw hashes of BOTH cameras are
checked. No gas-region matching, piston/plane subtraction, or density claim.
"""
from pathlib import Path
import argparse,json,csv,time,os
import numpy as np
from .phase_extractor import PhaseExtractor
from .packed_storage import FRAME_LEDGER, PACKED_FILE
from .raw_frames import frame_bytes, read_frame as read_verified, validate_packed_ledger
from .roi_match import BackgroundBank,roi_masks,feature_indices,phase_difference,region_rms,RECTS

def save_json(path,data):
    tmp=path.with_suffix('.tmp');tmp.write_text(json.dumps(data,indent=2,ensure_ascii=False,allow_nan=False),encoding='utf-8');os.replace(tmp,path)
def stats(a):
    a=np.asarray(a,float);a=a[np.isfinite(a)]
    return dict(n=len(a),median=float(np.median(a)),p95=float(np.percentile(a,95)),maximum=float(a.max())) if len(a) else dict(n=0)
def load_rows(root,report):
    allrows=[json.loads(s) for s in (root/FRAME_LEDGER).read_text(encoding='utf-8').splitlines()]
    declared = report.get('raw_storage') or {}
    packed_bytes = validate_packed_ledger(root, allrows, required=declared.get('format') == 'Mono12Packed')
    if packed_bytes is not None and (
            declared.get('format') != 'Mono12Packed' or declared.get('file') != PACKED_FILE
            or declared.get('ledger') != FRAME_LEDGER or declared.get('size_bytes') != packed_bytes
            or declared.get('finalized') is not True):
        raise ValueError('Mono12Packed run report disagrees with its frame ledger')
    if len(allrows)!=2*report['plan']['expected_frames_per_camera']:raise ValueError('Frame count in ledger differs from the capture plan')
    roles={};timing={}
    for role,cid in {'mach_zehnder':'DEV_000F314F18CA','nomarski':'DEV_000F314F2871'}.items():
        rows=[r for r in allrows if r['role']==role];n=report['plan']['expected_frames_per_camera']
        if len(rows)!=n or [r['index'] for r in rows]!=list(range(n)):raise ValueError('Frame count/order: '+role)
        if any(r['camera_id']!=cid or r['status']!='Complete' for r in rows):raise ValueError('Frame identity/status')
        ids=np.array([r['frame_id'] for r in rows]);ts=np.array([r['timestamp'] for r in rows],np.int64)
        if not np.all((np.diff(ids)==1)|((ids[:-1]==65535)&(ids[1:]==1))):raise ValueError('Frame ID gap')
        hz=float(rows[0]['timestamp_tick_hz']);dt=np.diff(ts)/hz
        if any(float(r['timestamp_tick_hz'])!=hz for r in rows) or not np.all(dt>0):raise ValueError('Timestamp unit/order')
        if np.max(np.abs(dt-np.median(dt)))>1e-4:raise ValueError('Frame timing gap >100 us')
        if any(r['nominal_time_s']!=r['index']/60 for r in rows):raise ValueError('Nominal time not index/60')
        timing[role]=dict(frames=n,measured_camera_fps=float((n-1)*hz/(ts[-1]-ts[0])),timestamp_tick_hz=hz,
            interval_min_s=float(dt.min()),interval_max_s=float(dt.max()),frame_id_gaps=0,timestamp_gaps=0)
        roles[role]=rows
    return roles,timing
def main(root):
    started=time.monotonic();report=json.loads((root/'run_report.json').read_text(encoding='utf-8'))
    if report['status']!='complete':raise ValueError('Capture is not complete; no successful-cycle analysis')
    out=root/'analysis_mz_ab';out.mkdir(exist_ok=False)
    rows,timing=load_rows(root,report);mz=rows['mach_zehnder'];n=len(mz);nref=3600;train=2400
    first=read_verified(root,mz[0]);ex=PhaseExtractor(first,role='mach_zehnder');z0=ex.field(first)
    amp=max(3.,.15*float(np.percentile(np.abs(z0),75)));good=np.zeros(z0.shape,np.int32)
    fields=np.lib.format.open_memmap(out/'mz_complex_fields.npy',mode='w+',dtype=np.complex64,shape=(n,)+z0.shape)
    raw_bytes=0;saturated={};verified={}
    for role in ('mach_zehnder','nomarski'):
        saturation=0
        for i,row in enumerate(rows[role]):
            a=read_verified(root,row);saturation+=int(np.count_nonzero(a>=4095));raw_bytes+=frame_bytes(root,row)
            if role=='mach_zehnder':
                fields[i]=ex.field(a)
                if i<train:good+=np.abs(fields[i])>=amp
            if (i+1)%1800==0:print('VERIFY_EXTRACT '+json.dumps(dict(role=role,frames=i+1,elapsed_s=time.monotonic()-started)),flush=True)
        saturated[role]=saturation;verified[role]=len(rows[role]);fields.flush()
    valid=(good>=.99*train)&(np.abs(z0)>=amp);masks=roi_masks(ex.xx,ex.yy,valid);bg=masks[0]|masks[1]
    central=valid&ex.measurement;idx=feature_indices(masks,64)
    if np.count_nonzero(central)<100:raise ValueError('Insufficient central fringe support')
    # Frozen first 40 s library; later 20 s is never its own reference.
    calibration=BackgroundBank(fields[:train],idx);cal=[];calcen=[]
    for start in range(train,nref,128):
        q=np.asarray(fields[start:min(start+128,nref)]);j,_=calibration.match(q)
        ph=phase_difference(q,fields[j]);cal.extend(region_rms(ph,bg).tolist());calcen.extend(region_rms(ph,central).tolist())
    threshold=float(np.percentile(cal,99));del calibration
    bank=BackgroundBank(fields[:nref],idx);phase_out=np.lib.format.open_memmap(out/'mz_wrapped_phase.npy',mode='w+',dtype=np.float32,shape=(n-nref,)+z0.shape)
    chosen=np.full(n,-1,np.int32);bg_rms=np.full(n,np.nan);a_rms=bg_rms.copy();b_rms=bg_rms.copy()
    central_rms=bg_rms.copy();fixed_rms=bg_rms.copy();bg_support=bg_rms.copy();central_mean=bg_rms.copy();quality=np.zeros(n,bool)
    for start in range(nref,n,128):
        end=min(start+128,n);q=np.asarray(fields[start:end]);j,chord=bank.match(q);r=np.asarray(fields[j])
        ph=phase_difference(q,r);dyn=valid[None]&(np.abs(q)>=amp)&(np.abs(r)>=amp)
        support=dyn[:,bg].mean(axis=1);ph[~dyn]=np.nan;phase_out[start-nref:end-nref]=ph
        chosen[start:end]=j;bg_rms[start:end]=region_rms(ph,bg);a_rms[start:end]=region_rms(ph,masks[0]);b_rms[start:end]=region_rms(ph,masks[1])
        central_rms[start:end]=region_rms(ph,central)
        central_mean[start:end]=np.angle(np.nanmean(np.exp(1j*ph[:,central]),axis=1))
        fixed=phase_difference(q,z0);fixed[~dyn]=np.nan;fixed_rms[start:end]=region_rms(fixed,central)
        bg_support[start:end]=support;quality[start:end]=(support>=.95)&(bg_rms[start:end]<=threshold)
        if (start-nref)//128%16==0:print('MATCH '+json.dumps(dict(processed=end-nref,total=n-nref)),flush=True)
    phase_out.flush();nominal=np.arange(n)/60.;schedule=report['valve_schedule']
    trial_rows=[];maps=[];traces=[];ttraces=[];all_pre=[];all_pulse=[];all_recovery=[];examples={}
    windows={'pre':(-.4,-.1),'pulse':(.016,.1001),'recovery':(.8,1.0)}
    for t,event in enumerate(schedule):
        opening=float(event['open_nominal_s']);relative=nominal-opening
        indices=np.flatnonzero((relative>=-1)&(relative<1.1))
        if len(indices)!=126:raise ValueError('Trial does not have 126 nominal frames')
        groups={k:np.flatnonzero((relative>=lo)&(relative<hi)) for k,(lo,hi) in windows.items()}
        pre=groups['pre'];pulse=groups['pulse'];rec=groups['recovery']
        if any(len(v)==0 for v in groups.values()):raise ValueError('Empty analysis window')
        all_pre.extend(pre);all_pulse.extend(pulse);all_recovery.extend(rec)
        trial_rows.append(dict(trial=t+1,pre_central_rms_rad=float(np.sqrt(np.mean(central_rms[pre]**2))),
            pre_fixed_rms_rad=float(np.sqrt(np.mean(fixed_rms[pre]**2))),pulse_central_rms_rad=float(np.sqrt(np.mean(central_rms[pulse]**2))),
            pulse_bg_rms_rad=float(np.sqrt(np.mean(bg_rms[pulse]**2))),pulse_match_pass_fraction=float(quality[pulse].mean()),
            recovery_central_rms_rad=float(np.sqrt(np.mean(central_rms[rec]**2))),pulse_frames=len(pulse)))
        mid=indices[np.argmin(np.abs(relative[indices]-.05))];maps.append(np.asarray(phase_out[mid-nref]).copy())
        traces.append(np.stack([central_rms[indices],fixed_rms[indices],bg_rms[indices],quality[indices]],axis=0));ttraces.append(relative[indices])
        if t in (0,(len(schedule)-1)//2,len(schedule)-1):
            for label,position in [('pre',-.15),('pulse',.05),('recovery',.9)]:
                k=indices[np.argmin(np.abs(relative[indices]-position))]
                examples[f'trial{t+1}_{label}_phase']=np.asarray(phase_out[k-nref]).copy()
                examples[f'trial{t+1}_{label}_raw']=read_verified(root,mz[k])
                examples[f'trial{t+1}_{label}_reference_index']=np.array(chosen[k])
    with (out/'trial_metrics.csv').open('w',newline='',encoding='utf-8') as f:
        w=csv.DictWriter(f,fieldnames=list(trial_rows[0]));w.writeheader();w.writerows(trial_rows)
    with (out/'frame_metrics.csv').open('w',newline='',encoding='utf-8') as f:
        keys=['index','nominal_time_s','timestamp','reference_index','background_rms_rad','roi_A_rms_rad','roi_B_rms_rad','central_rms_rad','central_mean_wrapped_rad','fixed_reference_rms_rad','background_valid_fraction','within_reference_calibration99']
        w=csv.writer(f);w.writerow(keys)
        for k in range(nref,n):w.writerow([k,nominal[k],mz[k]['timestamp'],chosen[k],bg_rms[k],a_rms[k],b_rms[k],central_rms[k],central_mean[k],fixed_rms[k],bg_support[k],bool(quality[k])])
    groups={'pre':np.array(all_pre),'pulse':np.array(all_pulse),'recovery':np.array(all_recovery)}
    np.savez_compressed(out/'results.npz',reference_first=first,valid=valid,bg_A=masks[0],bg_B=masks[1],central=central,xs=ex.xx[0],ys=ex.yy[:,0],
        calibration_bg_rms=np.array(cal),calibration_central_rms=np.array(calcen),nominal_time_s=nominal,chosen=chosen,bg_rms=bg_rms,a_rms=a_rms,b_rms=b_rms,
        central_rms=central_rms,fixed_rms=fixed_rms,central_mean=central_mean,quality=quality,traces=np.array(traces),times=np.array(ttraces),pulse_maps=np.array(maps),**examples)
    summary=dict(status='complete',camera_id='DEV_000F314F18CA',physical_role='mach_zehnder',source_run=str(root),
        background_rectangles_xyxy=[list(r) for r in RECTS],background_physical_basis='User confirmed these regions are outside the gas flow path before this new run',
        matching='Per-frame normalized complex phase, equal 64 features per A/B ROI; closest of first 3600 reference frames',
        gas_region_used_for_matching=False,post_match_piston_or_plane_subtraction=False,reference_contiguous_order_required=False,
        central_measurement_xyxy=[220,120,560,460],amplitude_threshold=amp,features_per_roi=64,
        calibration_train_frames=train,calibration_holdout_frames=nref-train,calibration_bg_rms=stats(cal),calibration_central_rms=stats(calcen),
        background_quality_threshold_rad=threshold,quality_threshold_basis='99th percentile of independent-in-time reference holdout; empirical consistency, not absolute phase accuracy',
        frame_groups={k:dict(frames=len(v),central_rms=stats(central_rms[v]),fixed_reference_rms=stats(fixed_rms[v]),background_rms=stats(bg_rms[v]),background_pass_fraction=float(quality[v].mean())) for k,v in groups.items()},
        trial_pre_rms=stats([r['pre_central_rms_rad'] for r in trial_rows]),trial_pre_fixed_rms=stats([r['pre_fixed_rms_rad'] for r in trial_rows]),
        raw_verified_frames=verified,raw_verified_bytes=raw_bytes,raw_saturated_pixels=saturated,camera_timing=timing,
        dg_master_commands=sum(s=='> *TRG' for s in report['dg_trace']),configured_valve_pulses=len(schedule),valve_completion=report['valve_completion'],
        handoff_lateness_host_s=report['handoff_lateness_host_s'],queue_high_water=report['queue_high_water'],time_axis='User-selected nominal index/60; original camera timestamps retained',
        limitations=['Actual output pulse edges and valve opening were not independently measured.',
        'The ~60 s handoff between two DG commands is PC scheduled.',
        'Background selection is physically confirmed by the user; new residuals can still include tilt, local vibration, and optical noise.',
        'Phase output is wrapped radians; no density inversion or turbulence classification was performed.'],runtime_s=time.monotonic()-started)
    summary['analysis_bytes']=sum(p.stat().st_size for p in out.iterdir() if p.is_file());summary['total_run_bytes']=sum(p.stat().st_size for p in root.rglob('*') if p.is_file())
    save_json(out/'summary.json',summary);print('ANALYSIS_RESULT '+json.dumps(summary),flush=True)
    return summary

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('root',type=Path);args=ap.parse_args();main(args.root)
