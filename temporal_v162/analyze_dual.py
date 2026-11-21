"""Both-camera saved-image phase analysis and audited decay archive.

MZ algorithm unchanged in its reference-refresh/pulse windows. Nomarski uses
its own frozen background masks and no plane subtraction. Density is never
silently equated between a shearing interferometer and a Mach-Zehnder.
"""
from pathlib import Path
import argparse,csv,hashlib,json,os,time
from .analysis_parallel import camera_pool,extract_frames,execution_settings,FRAME_WORKERS_PER_CAMERA
from .archive_storage import (DEFAULT_ARCHIVE_ROOT,archive_path,claim_archive,seal_archive,
    verify_archive,cleanup_local,load,digest,probe_writable,WORKING_RESERVE,LOCAL_RESERVE)
import shutil
import numpy as np
from .analyze_continuous_roi import load_rows,read_verified,stats,save_json
from .local_phase import LocalFourier
from .raw_frames import is_packed_row
from .refresh_match import RefreshMatcher
from .roi_match import phase_difference,region_rms

HERE=Path(__file__).resolve().parent

def masks_for_role(ex,valid,cfg):
    masks=[valid&(ex.xx>=x)&(ex.xx<x1)&(ex.yy>=y)&(ex.yy<y1)
           for x,y,x1,y1 in cfg['background_rectangles_xyxy']]
    split=((ex.xx//20+ex.yy//12)%2)==0
    train=[m&split for m in masks];held=[m&~split for m in masks]
    if min(np.count_nonzero(m) for m in train+held)<24:
        raise ValueError('Insufficient fringe support in frozen background masks')
    x,y,x1,y1=cfg['central_xyxy'];central=valid&(ex.xx>=x)&(ex.xx<x1)&(ex.yy>=y)&(ex.yy<y1)
    if np.count_nonzero(central)<100:raise ValueError('Insufficient gas-region support')
    return train,np.logical_or.reduce(held),central,np.logical_or.reduce(masks)

def circular_spread(a):
    finite=np.isfinite(a);count=finite.sum(axis=0)
    m=np.where(finite,np.exp(1j*a),0).sum(axis=0)/np.maximum(1,count)
    out=np.sqrt(np.maximum(0,-2*np.log(np.clip(abs(m),1e-8,1))))
    out[count<.9*len(a)]=np.nan;return out

def argon_conversion(wavelength_nm,path_length_mm):
    w=float(wavelength_nm);L=float(path_length_mm)
    if not 467.9<=w<=2058.7 or L<=0:raise ValueError('Invalid Ar conversion parameters')
    refractivity=1e-7*(643.2135+286060.21/(144-(w/1000)**-2))
    n0=101325/(1.380649e-23*288.15);K=refractivity/n0
    col=w*1e-9/(2*np.pi*K)
    return dict(column_m2_per_rad=col,average_m3_per_rad=col/(L*1e-3),
        wavelength_nm=w,path_length_mm=L,gas='neutral argon',phase_sign=1,
        source_doi='10.1364/JOSA.54.001362',path_length_status='ASSUMED',
        definition='Change relative to selected reference; single-pass path average, not 3D local density')

def process_role(root,out,role,rows,report,settings,ledger_hash):
    role_started=time.monotonic()
    folder=out/role;folder.mkdir(exist_ok=True)
    done=folder/'summary.json'
    settings_hash=hashlib.sha256(json.dumps(settings,sort_keys=True).encode()).hexdigest()
    if done.exists():
        previous=json.loads(done.read_text(encoding='utf-8'))
        if previous.get('status')=='complete':
            if previous['source_ledger_sha256']!=ledger_hash or previous['settings_sha256']!=settings_hash:
                raise ValueError('Existing analysis provenance differs')
            return previous
    n=len(rows);nref=int(report['plan']['reference_frames']);fps=float(report['plan']['fps'])
    if nref!=settings['reference_frames']:raise ValueError('Reference count mismatch')
    cfg=settings[role];first=read_verified(root,rows[0]);ex=LocalFourier(first,settings['sigma_px'])
    amp=max(3.,.15*float(np.percentile(abs(ex.field(first)),75)))
    fields_file=folder/'complex_fields.npy';extract_receipt=folder/'extraction_complete.json'
    train_count=min(2400,2*nref//3)
    if train_count < 1:raise ValueError('Reference needs training and holdout frames')
    if extract_receipt.exists():
        e=json.loads(extract_receipt.read_text())
        if e['source_ledger_sha256']!=ledger_hash or e['settings_sha256']!=settings_hash:
            raise ValueError('Cached extraction differs from source/settings')
        fields=np.load(fields_file,mmap_mode='r');good=np.load(folder/'valid_count.npy')
        sat=e['saturated_pixels'];raw_bytes=e['raw_bytes']
        if fields.shape!=(n,)+ex.xx.shape:raise ValueError('Cached field shape mismatch')
    else:
        fields=np.lib.format.open_memmap(fields_file,mode='w+',dtype=np.complex64,shape=(n,)+ex.xx.shape)
        good=np.zeros(ex.xx.shape,np.int32);sat=0;raw_bytes=0
        for i,z,clipped,nb in extract_frames(root,rows,ex):
            fields[i]=z;sat+=clipped;raw_bytes+=nb
            if i<train_count:good+=abs(z)>=amp
            if (i+1)%1200==0:print('DUAL_EXTRACT',root.name,role,i+1,flush=True)
        fields.flush();np.save(folder/'valid_count.npy',good)
        save_json(extract_receipt,dict(source_ledger_sha256=ledger_hash,settings_sha256=settings_hash,
            saturated_pixels=sat,raw_bytes=raw_bytes,raw_frames_verified=n))
    valid=good>=.99*train_count
    train,bg,central,allbg=masks_for_role(ex,valid,cfg)
    matcher=RefreshMatcher(fields,ex,train,valid,amp,initial=nref,plane=cfg['plane'])
    calmatcher=RefreshMatcher(fields,ex,train,valid,amp,initial=train_count,plane=cfg['plane'])
    cal=[]
    for start in range(train_count,nref,100):
        p,_,_,_=calmatcher.evaluate(np.arange(start,min(start+100,nref)));cal.extend(region_rms(p,bg))
    threshold=float(np.percentile(cal,99));del calmatcher
    phase=np.lib.format.open_memmap(folder/'wrapped_phase.npy',mode='w+',dtype=np.float32,shape=(n-nref,)+ex.xx.shape)
    chosen=np.full(n,-1,np.int32);drift_used=np.zeros(n,bool);coefs=np.zeros((n,3))
    trial_for=np.full(n,-1,np.int16);central_rms=np.full(n,np.nan);bg_rms=np.full(n,np.nan)
    support=np.full(n,np.nan);central_support=np.full(n,np.nan);covered=np.zeros(n,bool);covered[:nref]=True
    times=np.arange(n)/fps;drifts=[];updates=[];trace=[];relative=[];pulse=[];pre=[];examples={}
    last_update=None
    def evaluate(ids,update,trial):
        if not len(ids):return
        p,j,d,c=matcher.evaluate(ids,update)
        phase[ids-nref]=p;chosen[ids]=j;drift_used[ids]=d;coefs[ids]=c;trial_for[ids]=trial;covered[ids]=True
        central_rms[ids]=region_rms(p,central);bg_rms[ids]=region_rms(p,bg)
        support[ids]=np.isfinite(p[:,bg]).mean(axis=1);central_support[ids]=np.isfinite(p[:,central]).mean(axis=1)
    schedule=report['valve_schedule']
    for trial,event in enumerate(schedule):
        rel=times-event['open_nominal_s']
        ids=np.flatnonzero((rel>=-1)&(rel<1.1)&(np.arange(n)>=nref))
        training=np.flatnonzero((rel>=-.95)&(rel<-.45))
        validation=np.flatnonzero((rel>=-.4)&(rel<-.1))
        if len(training)<16 or set(training)&set(validation):raise ValueError('Invalid pre-reference windows')
        update=matcher.make_update(training);drifts.append(update['drift'])
        updates.append(dict(trial=trial+1,training_indices=training.tolist(),validation_indices=validation.tolist()))
        early=ids[ids<=training[-1]];late=ids[ids>training[-1]]
        evaluate(early,None,trial);evaluate(late,update,trial);last_update=update
        trace.append(np.stack([central_rms[ids],bg_rms[ids]]));relative.append(rel[ids])
        for group,dt,stack in [('pre',-.15,pre),('pulse',.05,pulse)]:
            k=int(ids[np.argmin(abs(rel[ids]-dt))]);stack.append(np.array(phase[k-nref]))
            if trial in (0,len(schedule)//2,len(schedule)-1):
                examples[f'trial{trial+1}_{group}_phase']=np.array(phase[k-nref]);examples[f'trial{trial+1}_{group}_index']=np.array(k)
        if (trial+1)%10==0:print('DUAL_MATCH',root.name,role,trial+1,flush=True)
    remaining=np.flatnonzero(~covered)
    for start in range(0,len(remaining),100):
        ids=remaining[start:start+100]
        use=last_update if len(ids) and ids.min()>last_update['indices'].max() else None
        evaluate(ids,use,len(schedule)-1 if use is not None else -1)
    phase.flush()
    if np.any(chosen[nref:]<0) or np.any(chosen[nref:]>=np.arange(nref,n)):raise ValueError('Noncausal/unassigned reference')
    if len({len(t) for t in relative})!=1:raise ValueError('Unequal trial trace lengths')
    meta=dict(xx=ex.xx,yy=ex.yy,valid=valid,central=central,bg=bg,fit_mask=np.logical_or.reduce(train),
        chosen=chosen,drift_used=drift_used,plane_coefs=coefs,trial_for_frame=trial_for,drift_maps=np.array(drifts),
        central_rms=central_rms,bg_rms=bg_rms,support=support,central_support=central_support,
        traces=np.array(trace),times=np.array(relative),pre_spread=circular_spread(np.array(pre)),
        pulse_spread=circular_spread(np.array(pulse)),**examples)
    np.savez_compressed(folder/'results.npz',**meta);save_json(folder/'updates.json',updates)
    # Read raw source pairs again for independent deterministic phase replay.
    X=np.stack([np.ones_like(ex.xx),(ex.xx-390)/390.,(ex.yy-290)/290.],axis=-1);audits=[]
    for trial in (0,len(schedule)//2,len(schedule)-1):
        for dt in (-.15,.05,.9):
            k=int(round((schedule[trial]['open_nominal_s']+dt)*fps));j=int(chosen[k])
            a=ex.field(read_verified(root,rows[k]));b=ex.field(read_verified(root,rows[j]))
            if drift_used[k]:b*=np.exp(1j*drifts[int(trial_for[k])])
            expected=phase_difference(a,b)
            expected=np.angle(np.exp(1j*(expected-X@coefs[k])))
            saved=phase[k-nref];finite=np.isfinite(saved)
            error=float(np.max(abs(np.angle(np.exp(1j*(expected[finite]-saved[finite]))))))
            if not np.isfinite(error) or error>2e-5:raise ValueError('Raw phase replay mismatch')
            audits.append(dict(index=k,reference_index=j,max_error_rad=error))
    density=dict(status='not_available',reason='Nomarski wavelength/shear and gas-free reference ray not calibrated')
    if role=='mach_zehnder':
        density=dict(status='conditional_conversion_available',**argon_conversion(cfg['wavelength_nm'],cfg['path_length_mm']))
    summary=dict(status='complete',version='1.6.0',camera=role,source_ledger_sha256=ledger_hash,settings_sha256=settings_hash,
        settings=cfg,sigma_px=settings['sigma_px'],extractor=ex.info,raw_frames_verified=n,raw_bytes=raw_bytes,
        execution=dict(process_id=os.getpid(),frame_workers=FRAME_WORKERS_PER_CAMERA,
                       elapsed_seconds=time.monotonic()-role_started),
        saturated_pixels=sat,amplitude_threshold=amp,grid_shape=list(ex.xx.shape),valid_fraction=float(valid.mean()),
        central_valid_pixels=int(central.sum()),background_calibration_threshold_rad=threshold,
        pre_central_rms=stats([np.sqrt(np.nanmean(x[central]**2)) for x in pre]),
        pulse_central_rms=stats([np.sqrt(np.nanmean(x[central]**2)) for x in pulse]),
        pre_between_trial_std_median_rad=float(np.nanmedian(meta['pre_spread'][central])),
        pulse_between_trial_std_median_rad=float(np.nanmedian(meta['pulse_spread'][central])),
        source_replay=audits,phase_definition='test-reference wrapped phase rad' if role=='mach_zehnder' else 'change in sheared-ray phase difference, wrapped rad',
        density=density,trial_count=len(schedule),probe_delay_ms=report['plan']['probe_delay_ms'],
        temporal_resolution_claim='none; nominal 60Hz times retained per user instruction',
        limitations=['No turbulence inference.','Nomarski output is differential phase, not automatically absolute gas density.',
                      'Matching regions frozen from previous run; remaining phase errors are reported, not optimized on new gas frames.'])
    save_json(done,summary);return summary

def main(root,settings_path=None,archive_root=DEFAULT_ARCHIVE_ROOT,delete_local=False):
    root=Path(root).resolve()
    use_recorded_reference=settings_path is None
    settings_path=Path(settings_path) if settings_path else HERE/'dual_analysis_settings.json'
    settings=json.loads(settings_path.read_text(encoding='utf-8'))
    report=json.loads((root/'run_report.json').read_text(encoding='utf-8'))
    if report['status']!='complete' or report.get('errors'):raise ValueError('Capture did not complete')
    rows,timing=load_rows(root,report);ledger_hash=hashlib.sha256((root/'continuous/frames.jsonl').read_bytes()).hexdigest()
    if delete_local and any(is_packed_row(role_rows[0]) for role_rows in rows.values()):
        raise ValueError('Keep the packed original and omit --delete-local-after-archive')
    if use_recorded_reference:
        settings['reference_frames']=report['plan']['reference_frames']
    target=archive_path(root,archive_root)
    lock=root/'DUAL_ANALYSIS_LOCK';fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY);os.close(fd)
    started=time.monotonic()
    try:
        probe_writable(Path(archive_root));claim_archive(root,target,ledger_hash)
        settings_hash=hashlib.sha256(json.dumps(settings,sort_keys=True).encode()).hexdigest()
        if (target/'archive_complete.json').exists():
            seal=verify_archive(root,target,full=False)
            if seal['settings_sha256']!=settings_hash:raise ValueError('Archived physical settings differ')
            result=load(target/'analysis_dual/summary.json')
            if delete_local:result['cleanup']=cleanup_local(root,target)
            result['elapsed_seconds_including_cleanup']=time.monotonic()-started
            return result
        if (root/'cleanup_state.json').exists():raise RuntimeError('Cleanup started but archive seal unavailable; no recomputation')
        if shutil.disk_usage(root).free<WORKING_RESERVE+LOCAL_RESERVE:raise RuntimeError('Need 28 GB local headroom for analysis')
        if shutil.disk_usage(target).free<15_000_000_000:raise RuntimeError('Need 15 GB archive headroom for one cycle')
        out=root/'analysis_dual';out.mkdir(exist_ok=True)
        print('DUAL_PARALLEL',json.dumps(execution_settings()),flush=True)
        with camera_pool() as pool:
            futures={r:pool.submit(process_role,root,out,r,rows[r],report,settings,ledger_hash)
                     for r in ('mach_zehnder','nomarski')}
            roles={r:future.result() for r,future in futures.items()}
        from .retain_dual import archive_dual
        retention=archive_dual(root,rows,report,roles,out=target/'retention_dual',delete_local=delete_local)
        from .render_dual import render
        render(root,out)
        summary=dict(status='complete',version='1.6.0',roles=roles,retention=retention,camera_timing=timing,
            execution=execution_settings(),
            archive_root=str(target),local_source_cleanup_requested=bool(delete_local),
            elapsed_seconds=time.monotonic()-started,source_ledger_sha256=ledger_hash,
            elapsed_scope='analysis and retention, before archive seal verification and local cleanup',
            nominal_clock_gate_waived_by_user=True)
        save_json(out/'summary.json',summary)
        seal_archive(root,target,settings_hash)
        if delete_local:summary['cleanup']=cleanup_local(root,target)
        summary['elapsed_seconds_including_cleanup']=time.monotonic()-started
        print('DUAL_ANALYSIS_COMPLETE',root.name,str(target),flush=True);return summary
    finally:lock.unlink()

if __name__=='__main__':
    p=argparse.ArgumentParser(description='Analyze a completed capture and verify an offline analysis archive.')
    p.add_argument('root',type=Path,help='Completed delay directory containing run_report.json')
    p.add_argument('--settings',type=Path)
    p.add_argument('--archive-root',type=Path,default=Path(DEFAULT_ARCHIVE_ROOT))
    p.add_argument('--delete-local-after-archive',action='store_true',help='Legacy TIFF capture cleanup only')
    a=p.parse_args();main(a.root,a.settings,a.archive_root,a.delete_local_after_archive)
