"""Offline, non-destructive decay retention for Temporal_Cycle_Test v1.3.0.

No hardware access. Never deletes source data. Nomarski is kept in full until
its own validated phase/reference/recovery pipeline is available.
"""
from pathlib import Path
import argparse, hashlib, io, json, os, shutil, time
from concurrent.futures import ThreadPoolExecutor
import numpy as np
import tifffile
from PIL import Image

VERSION = '1.0.0'
ROLES = ('mach_zehnder', 'nomarski')

def atomic_json(path, value):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + '.partial')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

def checksum(a):
    a = np.ascontiguousarray(a)
    h = hashlib.sha256()
    h.update(str(a.dtype).encode('ascii'))
    h.update(json.dumps(list(a.shape)).encode('ascii'))
    h.update(memoryview(a).cast('B'))
    return h.hexdigest()

def read_source(root, row):
    path = (root / row['file']).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Image path escapes source run')
    a = tifffile.imread(path)
    if a.dtype != np.uint16 or a.shape != (580, 780) or a.max() > 4095:
        raise ValueError('Unexpected image type, size or 12-bit range')
    if checksum(a) != row['sha256_pixels']:
        raise ValueError('Source pixel hash mismatch: ' + row['file'])
    return a

def png_bytes(a):
    buf = io.BytesIO()
    Image.fromarray(a).save(buf, format='PNG', compress_level=6)
    data = buf.getvalue()
    if data[24] != 16:
        raise ValueError('PNG is not 16 bit')
    return data

def read_png(source):
    with Image.open(source) as im:
        a = np.array(im)
    if a.ndim != 2 or np.any(a < 0) or np.any(a > 4095):
        raise ValueError('Invalid decoded PNG values')
    return a.astype(np.uint16)

def choose_frames(times, signal, support, schedule, minimum_end_s=1.1,
                  recovery_floor_rad=.02, stable_frames=6, extend_unresolved_tail=True):
    """Keep complete recovery window; ambiguous endings extend to next opening.

    .02 rad is a retention screen, not the previous background quality gate.
    The end time is relative to opening. Fixed-window mode flags uncertainty
    without extending the window; this does not certify physical zero gas.
    """
    selected = set(); records = []
    for i, event in enumerate(schedule):
        rel = times - event['open_nominal_s']
        pre = np.flatnonzero((rel >= -.4) & (rel < -.1))
        tail = np.flatnonzero((rel >= .1) & (rel < minimum_end_s))[-stable_frames:]
        if len(pre) < 10:
            raise ValueError('Insufficient independent pre-valve validation')
        values = signal[pre]
        med = float(np.median(values)); mad = float(np.median(abs(values-med)))
        threshold = max(recovery_floor_rad, med + 3*1.4826*mad)
        baseline_ok = bool(np.all(np.isfinite(values)) and med <= recovery_floor_rad)
        recovered = bool(baseline_ok and len(tail) == stable_frames
                         and np.all(np.isfinite(signal[tail]))
                         and np.all(signal[tail] <= threshold)
                         and np.all(support[tail] >= .95))
        end = minimum_end_s
        if not recovered and extend_unresolved_tail:
            end = (schedule[i+1]['open_nominal_s'] - event['open_nominal_s']
                   if i+1 < len(schedule) else times[-1] - event['open_nominal_s'] + 1e-8)
        event_ids = np.flatnonzero((rel >= 0) & (rel < end))
        selected.update(map(int, event_ids))
        # Both a held-out baseline and the last pre-opening frame are retained.
        before = np.flatnonzero(rel < 0)
        pre_ids = [int(pre[np.argmin(abs(rel[pre]+.15))]), int(before[-1])]
        selected.update(pre_ids)
        records.append(dict(trial=int(event['trial']), nominal_end_s=float(end),
            event_frames=len(event_ids), baseline_indices=pre_ids,
            recovery_confirmed_by_screen=recovered, baseline_median_rad=med,
            retention_threshold_rad=float(threshold), tail_indices=tail.tolist(),
            reason='fixed_window_recovered' if recovered else
                   'uncertain_recovery_keep_until_next_open_or_record_end' if extend_unresolved_tail else
                   'uncertain_recovery_flagged_fixed_window_no_extension'))
    return np.array(sorted(selected), dtype=np.int32), records

def load_inputs(root):
    report = json.loads((root/'run_report.json').read_text(encoding='utf-8'))
    if report['status'] != 'complete' or report.get('errors'):
        raise ValueError('Only a complete error-free capture can be compacted')
    summary = json.loads((root/'analysis_mz_c1/summary.json').read_text(encoding='utf-8'))
    verification = json.loads((root/'analysis_mz_c1/verification.json').read_text(encoding='utf-8'))
    if summary['status'] != 'complete' or verification['status'] != 'passed':
        raise ValueError('Original phase verification did not pass')
    rows = {r: [] for r in ROLES}
    with (root/'continuous/frames.jsonl').open(encoding='utf-8') as f:
        for line in f:
            row = json.loads(line); rows[row['role']].append(row)
    for role in ROLES:
        rows[role].sort(key=lambda row: row['index'])
        if len(rows[role]) != report['saved'][role]:
            raise ValueError('Frame ledger count mismatch')
        if [r['index'] for r in rows[role]] != list(range(len(rows[role]))):
            raise ValueError('Duplicate/missing frame indices')
    if len(rows[ROLES[0]]) != len(rows[ROLES[1]]):
        raise ValueError('Unequal camera frame counts')
    data = np.load(root/'analysis_mz_c1/local_C1_refresh_results.npz', allow_pickle=False)
    return report, summary, rows, data

def build_plan(root, sample_count=96):
    report, summary, rows, z = load_inputs(root)
    n = len(rows[ROLES[0]]); fps = float(report['plan']['fps'])
    nref = int(report['plan']['reference_frames'])
    times = np.arange(n)/fps
    selected, trials = choose_frames(times, z['central_rms'], z['support'], report['valve_schedule'])
    if np.any(selected < nref):
        raise ValueError('Selected phase frame precedes analysis array')
    refs = z['chosen'][selected]
    if np.any(refs < 0) or np.any(refs >= selected):
        raise ValueError('Invalid or noncausal reference')
    keep_mz = np.unique(np.r_[selected, refs, 0]).astype(int)
    keep = {'mach_zehnder': keep_mz.tolist(), 'nomarski': list(range(n))}
    measurements = {}
    for role in ROLES:
        ids = np.array(keep[role]); ids = ids[np.unique(np.linspace(0,len(ids)-1,min(sample_count,len(ids))).astype(int))]
        sizes=[]
        for idx in ids:
            a = read_source(root, rows[role][int(idx)])
            encoded = png_bytes(a)
            if not np.array_equal(a, read_png(io.BytesIO(encoded))):
                raise ValueError('PNG pixel round trip failed')
            sizes.append(len(encoded))
        measurements[role] = dict(samples=len(sizes),indices=ids.tolist(),
            mean_bytes=float(np.mean(sizes)),p95_bytes=float(np.percentile(sizes,95)),
            minimum_bytes=min(sizes),maximum_bytes=max(sizes),pixel_roundtrip='passed')
    grid = int(z['xx'].size); result_count = len(selected)
    # Forecast includes phase AND density float32 arrays for BOTH cameras.
    # This is only a reserve: Nomarski reconstruction is not implemented.
    results_bytes = result_count*grid*4*4
    overhead = 50_000_000
    safe_png_bytes=sum(len(keep[r])*measurements[r]['mean_bytes'] for r in ROLES)
    # Hypothetical Nomarski matched references: at most one per retained frame.
    prospective_nomarski_count = min(n, 2*result_count+1)
    prospective_raw = len(keep_mz)*measurements['mach_zehnder']['mean_bytes'] + prospective_nomarski_count*measurements['nomarski']['mean_bytes']
    future = dict(cycle_bytes=prospective_raw+results_bytes+overhead,
        all_167_bytes=(prospective_raw+results_bytes+overhead)*167,
        condition='Nomarski validated selection exists; assumes same event count and grid as MZ',
        nomarski_raw_upper_frame_count=prospective_nomarski_count)
    free = shutil.disk_usage(root).free
    return dict(schema=1,version=VERSION,source_run=str(root.resolve()),
        source_ledger_sha256=hashlib.sha256((root/'continuous/frames.jsonl').read_bytes()).hexdigest(),
        source_phase_metadata_sha256=hashlib.sha256((root/'analysis_mz_c1/local_C1_refresh_results.npz').read_bytes()).hexdigest(),
        policy=dict(minimum_post_open_s=1.1,nominal_time_basis=True,tail_consecutive_frames=6,
            tail_threshold_floor_rad=.02,pre_frames_per_trial=2,automatic_source_deletion=False,
            unresolved_tail='Keep through next valve opening or record end; flag for review',
            nomarski='Keep ALL raw frames: no validated phase/recovery/reference mapping yet'),
        selected_phase_indices=selected.tolist(),keep_raw_indices=keep,trials=trials,
        counts=dict(selected_phase_frames=result_count,raw_by_role={r:len(keep[r]) for r in ROLES},
            mz_unique_references=len(np.unique(refs)),
            unresolved_trials=[t['trial'] for t in trials if not t['recovery_confirmed_by_screen']]),
        measured_png=measurements,analysis_grid=list(z['xx'].shape),
        estimate=dict(current_safe_raw_png_bytes=safe_png_bytes,
            two_camera_phase_and_density_uncompressed_bytes=results_bytes,metadata_allowance_bytes=overhead,
            cycle_with_all_four_maps_bytes=safe_png_bytes+results_bytes+overhead,
            all_167_with_all_four_maps_bytes=(safe_png_bytes+results_bytes+overhead)*167,
            future_both_cameras_selected=future,free_bytes=free,working_reserve_bytes=60_000_000_000,
            fits_current_disk=bool(free >= (safe_png_bytes+results_bytes+overhead)*167+60_000_000_000)),
        limitations=['Recovery screen is not proof of zero gas or independent Nomarski recovery.',
            'No source deletion. No 167-cycle acquisition controller or delay scan is added.',
            'Wrapped phase, selected references and corrections are preserved without new phase fitting.',
            'Global initial reference search cannot be repeated from compacted MZ images alone.',
            'Density result sizes are estimates; this archiver does not invent missing Nomarski maps.'])

def archive(root, out, plan, sample_only=False):
    if out.resolve()==root.resolve() or root.resolve().is_relative_to(out.resolve()):
        raise ValueError('Archive must be separate from the source root')
    if any(out.resolve().is_relative_to((root/name).resolve()) for name in ['continuous','analysis_mz_c1']):
        raise ValueError('Archive must not overlap input data directories')
    report, summary, rows, z = load_inputs(root)
    current_hash=hashlib.sha256((root/'continuous/frames.jsonl').read_bytes()).hexdigest()
    if current_hash != plan['source_ledger_sha256']:
        raise ValueError('Source ledger changed since planning')
    if hashlib.sha256((root/'analysis_mz_c1/local_C1_refresh_results.npz').read_bytes()).hexdigest() != plan['source_phase_metadata_sha256']:
        raise ValueError('Source analysis changed since planning')
    out.mkdir(parents=True,exist_ok=True)
    lock=out/'WRITE_LOCK'
    fd=os.open(lock,os.O_CREAT|os.O_EXCL|os.O_WRONLY)
    os.close(fd)
    try:
        prior=out/'retention_plan.json'
        if prior.exists():
            old=json.loads(prior.read_text(encoding='utf-8'))
            if old['source_ledger_sha256'] != current_hash:
                raise ValueError('Output belongs to a different source')
        atomic_json(out/'retention_plan.json',plan)
        keep = plan['keep_raw_indices']
        if sample_only:
            keep={r:plan['measured_png'][r]['indices'] for r in ROLES}
        if (out/'archive_summary.json').exists():
            previous=json.loads((out/'archive_summary.json').read_text(encoding='utf-8'))
            if previous.get('source_ledger_sha256') != current_hash or previous.get('sample_only') != sample_only:
                raise ValueError('Output belongs to a different source or mode')
        verified=0; total_bytes=0; manifest=[]
        for role in ROLES:(out/'raw'/role).mkdir(parents=True,exist_ok=True)
        def write_one(job):
            role,index=job;row=rows[role][index]
            dst=out/'raw'/role/f'{index:06d}.png'
            if dst.exists():
                decoded=read_png(dst)
            else:
                if shutil.disk_usage(out).free < 5_000_000_000:
                    raise RuntimeError('Archive paused: less than 5 GB free; sources untouched')
                a=read_source(root,row); encoded=png_bytes(a)
                tmp=dst.with_suffix('.png.partial')
                with tmp.open('wb') as f:
                    f.write(encoded);f.flush();os.fsync(f.fileno())
                decoded=read_png(tmp)
                if checksum(decoded)!=row['sha256_pixels']:
                    raise ValueError('Written PNG hash mismatch')
                os.replace(tmp,dst)
            if checksum(decoded)!=row['sha256_pixels']:
                raise ValueError('Archived PNG hash mismatch')
            return dst.stat().st_size,dict(row,archived_file=dst.relative_to(out).as_posix())
        jobs=[(role,index) for role in ROLES for index in keep[role]]
        # At most 24 images in flight; unique output filenames; ordered manifest.
        with ThreadPoolExecutor(max_workers=3) as pool:
            for start in range(0,len(jobs),24):
                for size,row in pool.map(write_one,jobs[start:start+24]):
                    total_bytes+=size;verified+=1;manifest.append(row)
                    if verified%500==0:print('ARCHIVED_VERIFIED',verified,flush=True)
        atomic_json(out/'frame_manifest.json',manifest)
        if not sample_only:
            indices=np.array(plan['selected_phase_indices'],dtype=np.int32)
            stored=np.load(root/'analysis_mz_c1/mz_c1_wrapped_phase.npy',mmap_mode='r')
            np.savez_compressed(out/'mz_replay_metadata.npz',indices=indices,
                chosen=z['chosen'][indices],drift_used=z['drift_used'][indices],
                plane_coefs=z['plane_coefs'][indices],trial_for_frame=z['trial_for_frame'][indices],
                drift_maps=z['drift_maps'],xx=z['xx'],yy=z['yy'],valid=z['valid'],
                central=z['central'],bg=z['bg'],fit_mask=z['fit_mask'])
            result_dir=out/'mz_phase';result_dir.mkdir(exist_ok=True)
            for start in range(0,len(indices),128):
                ids=indices[start:start+128]; a=np.array(stored[ids-report['plan']['reference_frames']])
                target=result_dir/f'{start:06d}.npz'
                np.savez_compressed(target,indices=ids,phase_rad=a)
                with np.load(target,allow_pickle=False) as check:
                    if not np.array_equal(check['phase_rad'],a,equal_nan=True):
                        raise ValueError('Phase-array round trip failed')
            for name in ['run_report.json','hardware_summary.json']:
                shutil.copy2(root/name,out/name)
            shutil.copy2(root/'analysis_mz_c1/summary.json',out/'analysis_summary.json')
            shutil.copy2(root/'analysis_mz_c1/verification.json',out/'source_verification.json')
            code=out/'replay_code';code.mkdir(exist_ok=True)
            for name in ['retain_decay.py','replay_archive.py','local_phase.py','phase_extractor.py']:
                p=Path(__file__).with_name(name)
                if not p.is_file():raise FileNotFoundError('Missing replay source: '+name)
                shutil.copy2(p,code/name)
        result=dict(status='sample_verified' if sample_only else 'archive_verified',
            sample_only=sample_only,source_ledger_sha256=current_hash,
            raw_png_count=verified,raw_png_bytes=total_bytes,
            automatic_source_deletion=False,source_tiffs_untouched=True,
            selected_mz_results_saved=not sample_only,nomarski_results_available=False,
            total_directory_bytes=sum(p.stat().st_size for p in out.rglob('*') if p.is_file()))
        atomic_json(out/'archive_summary.json',result);return result
    finally:
        lock.unlink()

def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('root',type=Path);ap.add_argument('--out',type=Path,required=True)
    ap.add_argument('--archive',action='store_true');ap.add_argument('--sample-only',action='store_true')
    args=ap.parse_args()
    plan=build_plan(args.root)
    args.out.mkdir(parents=True,exist_ok=True)
    print(json.dumps({k:plan[k] for k in ['counts','estimate','measured_png']},indent=2),flush=True)
    if args.archive or args.sample_only:
        print(json.dumps(archive(args.root,args.out,plan,args.sample_only),indent=2),flush=True)
    else:
        target=args.out/'retention_plan.json'
        if target.exists():
            old=json.loads(target.read_text(encoding='utf-8'))
            if old['source_ledger_sha256']!=plan['source_ledger_sha256']:
                raise ValueError('Output belongs to a different source')
        atomic_json(target,plan)

if __name__=='__main__':main()
