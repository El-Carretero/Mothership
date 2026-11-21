"""Non-destructive, both-camera decay retention with raw pixel and phase replay."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import hashlib,json,os,shutil
import numpy as np
from .retain_decay import choose_frames,png_bytes,read_png,checksum,atomic_json
from .raw_frames import read_frame
from .local_phase import LocalFourier
from .roi_match import phase_difference
ROLES=('mach_zehnder','nomarski')

def selection(data,times,schedule):
    by_role={};records={}
    for role,z in data.items():
        by_role[role],records[role]=choose_frames(times,z['central_rms'],z['central_support'],schedule,minimum_end_s=.6,extend_unresolved_tail=False)
    selected=np.unique(np.concatenate(list(by_role.values()))).astype(np.int32)
    keep={r:np.unique(np.r_[selected,z['chosen'][selected],0]).astype(int) for r,z in data.items()}
    for r,z in data.items():
        if np.any(z['chosen'][selected]<0) or np.any(z['chosen'][selected]>=selected):raise ValueError('Noncausal archive reference')
    return selected,keep,records

def archive_dual(root,rows,report,summaries,out=None,delete_local=False):
    root=Path(root);out=Path(out) if out is not None else root/'retention_dual';out.mkdir(parents=True,exist_ok=True)
    ledger_hash=hashlib.sha256((root/'continuous/frames.jsonl').read_bytes()).hexdigest()
    data={r:np.load(root/'analysis_dual'/r/'results.npz',allow_pickle=False) for r in ROLES}
    n=len(rows[ROLES[0]]);nref=report['plan']['reference_frames']
    selected,keep,records=selection(data,np.arange(n)/report['plan']['fps'],report['valve_schedule'])
    if np.any(selected<nref):raise ValueError('Archive phase before reference boundary')
    plan=dict(source_ledger_sha256=ledger_hash,selected_indices=selected.tolist(),
        raw_indices={r:a.tolist() for r,a in keep.items()},recovery=records,
        policy='Both cameras retain opening-to-0.6s fixed window: 0.1s injection plus 0.5s decay; two pre frames, selected references and first guide. Unresolved recovery is flagged without extension',
        automatic_source_deletion=bool(delete_local),minimum_post_open_s=.6,post_close_decay_s=.5,extend_unresolved_tail=False,
        recovery_screen_limitation='Retention screen does not prove zero gas or physical phase accuracy')
    prior=out/'retention_plan.json'
    if prior.exists() and json.loads(prior.read_text())!=plan:raise ValueError('Archive plan/provenance changed')
    atomic_json(prior,plan)
    manifest=[];sizes={r:0 for r in ROLES}
    for role in ROLES:(out/'raw'/role).mkdir(parents=True,exist_ok=True)
    def write_one(job):
        role,k=job;row=rows[role][k];dst=out/'raw'/role/f'{k:06d}.png'
        source = read_frame(root,row)
        pixel_hash = checksum(source)
        if not dst.exists():
            if shutil.disk_usage(out).free<5_000_000_000:raise RuntimeError('Archive needs 5 GB reserve')
            encoded=png_bytes(source);tmp=dst.with_suffix('.png.partial');tmp.write_bytes(encoded)
            if checksum(read_png(tmp))!=pixel_hash:raise ValueError('PNG write mismatch')
            os.replace(tmp,dst)
        if checksum(read_png(dst))!=pixel_hash:raise ValueError('PNG pixel mismatch')
        return role,dst.stat().st_size,dict(row,sha256_pixels=pixel_hash,archived_file=dst.relative_to(out).as_posix())
    jobs=[(r,int(k)) for r in ROLES for k in keep[r]]
    with ThreadPoolExecutor(max_workers=3) as pool:
        for start in range(0,len(jobs),24):
            for r,size,row in pool.map(write_one,jobs[start:start+24]):sizes[r]+=size;manifest.append(row)
            if start%1200==0:print('DUAL_ARCHIVE',root.name,start,len(jobs),flush=True)
    atomic_json(out/'frame_manifest.json',manifest)
    audits={}
    for role,z in data.items():
        dest=out/role;dest.mkdir(exist_ok=True)
        stored=np.load(root/'analysis_dual'/role/'wrapped_phase.npy',mmap_mode='r')
        phase=np.lib.format.open_memmap(dest/'phase_rad.npy',mode='w+',dtype=np.float32,shape=(len(selected),)+z['xx'].shape)
        for start in range(0,len(selected),100):phase[start:start+100]=stored[selected[start:start+100]-nref]
        phase.flush()
        for start in range(0,len(selected),100):
            if not np.array_equal(phase[start:start+100],stored[selected[start:start+100]-nref],equal_nan=True):raise ValueError('Phase copy mismatch')
        np.savez_compressed(dest/'replay_metadata.npz',indices=selected,
            **{k:z[k][selected] for k in ['chosen','drift_used','plane_coefs','trial_for_frame']},
            **{k:z[k] for k in ['xx','yy','valid','central','bg','fit_mask','drift_maps']})
        atomic_json(dest/'analysis_summary.json',summaries[role])
        ex=LocalFourier(read_png(out/'raw'/role/'000000.png'),summaries[role]['sigma_px'])
        X=np.stack([np.ones_like(ex.xx),(ex.xx-390)/390.,(ex.yy-290)/290.],axis=-1);audits[role]=[]
        positions=np.unique(np.linspace(0,len(selected)-1,12).astype(int))
        for pos in positions:
            k=int(selected[pos]);j=int(z['chosen'][k]);a=ex.field(read_png(out/'raw'/role/f'{k:06d}.png'));b=ex.field(read_png(out/'raw'/role/f'{j:06d}.png'))
            if z['drift_used'][k]:b*=np.exp(1j*z['drift_maps'][z['trial_for_frame'][k]])
            p=np.angle(np.exp(1j*(phase_difference(a,b)-X@z['plane_coefs'][k])));saved=phase[pos];finite=np.isfinite(saved)
            err=float(np.max(abs(np.angle(np.exp(1j*(p[finite]-saved[finite]))))))
            if not np.isfinite(err) or err>2e-5:raise ValueError('Archived phase replay mismatch')
            audits[role].append(dict(frame=k,reference=j,max_error_rad=err))
        del phase,stored
    for name in ['run_report.json']:shutil.copy2(root/name,out/name)
    code=out/'replay_code';code.mkdir(exist_ok=True)
    for name in ['replay_dual_archive.py','retain_dual.py','retain_decay.py','local_phase.py','phase_extractor.py','roi_match.py']:
        shutil.copy2(Path(__file__).with_name(name),code/name)
    total=sum(p.stat().st_size for p in out.rglob('*') if p.is_file())
    # Same 100 ms retention baseline, including its own actual selected references.
    times=np.arange(n)/report['plan']['fps'];old=set()
    for ev in report['valve_schedule']:
        rel=times-ev['open_nominal_s'];old.update(np.flatnonzero((rel>=0)&(rel<.1)).tolist())
    old=np.array(sorted(old),int);old_counts={};old_bytes=0
    for role,z in data.items():
        oldkeep=set(np.r_[old,z['chosen'][old],0].tolist());old_counts[role]=len(oldkeep)
        old_bytes+=sum((out/'raw'/role/f'{k:06d}.png').stat().st_size for k in oldkeep)
    grid=data[ROLES[0]]['xx'].size
    old_bytes+=len(old)*grid*4*2
    reserve_four_maps=total+len(selected)*grid*4*2+50_000_000
    result=dict(status='archive_verified',source_ledger_sha256=ledger_hash,
        selected_phase_frames_per_camera=len(selected),raw_png_count=len(jobs),raw_png_counts={r:len(keep[r]) for r in ROLES},
        raw_png_bytes_by_camera=sizes,total_directory_bytes=total,phase_saved_both_cameras=True,
        density_maps_saved=False,density_limitation='Nomarski optical calibration unavailable; MZ conversion coefficients supplied with assumed path length',
        source_raw_untouched_before_cleanup=True,automatic_source_deletion=bool(delete_local),archived_phase_replay=audits,
        unresolved_recovery_trials={r:[x['trial'] for x in rec if not x['recovery_confirmed_by_screen']] for r,rec in records.items()},
        storage=dict(old_100ms_raw_and_two_phase_bytes=old_bytes,old_raw_counts=old_counts,
            decay_archive_bytes=total,additional_bytes_vs_100ms=total-old_bytes,
            two_phase_and_two_future_density_reserve_bytes=reserve_four_maps,
            reserve_33_bytes=reserve_four_maps*33,free_bytes=shutil.disk_usage(out).free,
            archive_directory=str(out.resolve()),local_free_bytes=shutil.disk_usage(root).free))
    atomic_json(out/'archive_summary.json',result)
    for z in data.values():z.close()
    return result
