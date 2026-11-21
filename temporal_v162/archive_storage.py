"""Separate acquisition storage from verified, immutable retained data.

Only explicitly journaled TIFFs and known analysis outputs may be deleted.
An archive seal, full file hashes, pixel/phase replay receipts, and source
identity must all validate before the first local image is removed.
"""
from pathlib import Path
import hashlib,json,math,os,shutil,tempfile

DEFAULT_ARCHIVE_ROOT = r'D:\Exp'
LOCAL_RESERVE = 20_000_000_000
WORKING_RESERVE = 8_000_000_000
ARCHIVE_PER_CYCLE = 15_000_000_000
ROLES = ('mach_zehnder','nomarski')
ROLE_KEEP = ('summary.json','results.npz','updates.json','extraction_complete.json','valid_count.npy')
ROLE_DISCARD = ('complex_fields.npy','wrapped_phase.npy')

def digest(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(4*1024*1024),b''):h.update(block)
    return h.hexdigest()

def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=path.parent,delete=False) as f:
        tmp=Path(f.name);json.dump(value,f,indent=2,ensure_ascii=False,allow_nan=False);f.flush();os.fsync(f.fileno())
    try:os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)

def load(path):return json.loads(Path(path).read_text(encoding='utf-8'))

def safe_file(base,relative):
    base=Path(base).resolve();rel=Path(relative)
    if rel.is_absolute() or '..' in rel.parts:raise ValueError('Unsafe relative data path')
    path=base/rel
    for p in (path,*path.parents):
        if p==base:break
        if p.is_symlink() or (p.exists() and getattr(p.stat(),'st_file_attributes',0)&1024):
            raise ValueError('Links/reparse points are not accepted for retained data or cleanup')
    if not path.resolve().is_relative_to(base):raise ValueError('Data path escapes its root')
    return path

def archive_path(root,archive_root=DEFAULT_ARCHIVE_ROOT):
    root=Path(root).resolve();base=Path(archive_root)
    if not base.is_absolute():raise ValueError('Archive root must be an absolute path')
    target=base.resolve()/root.parent.name/root.name
    if target.is_relative_to(root) or root.is_relative_to(target):raise ValueError('Source and archive must be separate')
    return target

def claim_archive(root,target,ledger_hash):
    root=Path(root).resolve();target=Path(target).resolve()
    if target.is_relative_to(root) or root.is_relative_to(target):raise ValueError('Source and archive overlap')
    identity=dict(source_root=str(root),source_ledger_sha256=ledger_hash)
    owner=target/'source_identity.json'
    if owner.exists():
        if load(owner)!=identity:raise ValueError('Archive destination belongs to another source')
    else:
        if target.exists() and any(target.iterdir()):raise ValueError('Refusing an unowned nonempty archive directory')
        target.mkdir(parents=True,exist_ok=True);atomic_json(owner,identity)
    return target

def raw_reserve(frames):
    # Known full sensor uint16 images plus generous TIFF header and journal allowance.
    return 2*int(frames)*(780*580*2+4096+2048)

def capacity_requirements(plan,remaining=None):
    count=plan['cycles'] if remaining is None else remaining
    # A subsequent capture is gated on verified archive + deletion of the prior cycle.
    if not 0<=count<=plan['cycles']:raise ValueError('Invalid remaining cycle count')
    return dict(local_bytes=min(1,count)*raw_reserve(plan['expected_frames_per_camera'])+WORKING_RESERVE+LOCAL_RESERVE,
                archive_bytes=plan['cycles']*ARCHIVE_PER_CYCLE+LOCAL_RESERVE)

def probe_writable(folder):
    folder=Path(folder)
    if not folder.is_absolute() or not Path(folder.anchor).is_dir():raise ValueError('Archive volume unavailable')
    folder.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile('wb',dir=folder,prefix='.storage_probe_',delete=False) as f:
        path=Path(f.name);f.write(b'verified archive write probe\n');f.flush();os.fsync(f.fileno())
    try:
        if path.read_bytes()!=b'verified archive write probe\n':raise IOError('Archive write/read probe failed')
    finally:path.unlink()

def check_capacity(root,archive_root,plan,remaining=None):
    root=Path(root).resolve();archive_root=Path(archive_root)
    if not root.parent.is_dir():raise ValueError('Local capture parent directory does not exist')
    archive_path(root/'cycle_probe',archive_root)
    probe_writable(archive_root)
    need=capacity_requirements(plan,remaining)
    local_free=shutil.disk_usage(root.parent).free;archive_free=shutil.disk_usage(archive_root).free
    if os.stat(root.parent).st_dev==os.stat(archive_root).st_dev:
        if local_free<need['local_bytes']+need['archive_bytes']:raise RuntimeError('Combined capture/archive capacity insufficient')
    else:
        if local_free<need['local_bytes']:raise RuntimeError(f"Local storage needs {need['local_bytes']/1e9:.1f} GB; available {local_free/1e9:.1f} GB")
        if archive_free<need['archive_bytes']:raise RuntimeError('Archive capacity insufficient')
    return dict(status='passed',**need,local_free_bytes=local_free,archive_free_bytes=archive_free,
                archive_root=str(archive_root.resolve()),automatic_source_deletion='after_verified_archive')

def copy_checked(source,destination):
    destination=Path(destination);destination.parent.mkdir(parents=True,exist_ok=True)
    tmp=destination.with_name(destination.name+'.copying')
    with Path(source).open('rb') as src,tmp.open('wb') as dst:
        shutil.copyfileobj(src,dst,4*1024*1024);dst.flush();os.fsync(dst.fileno())
    if digest(source)!=digest(tmp):raise IOError('Archive copy differs: '+str(source))
    os.replace(tmp,destination)

def seal_archive(root,target,settings_hash):
    root=Path(root).resolve();target=Path(target).resolve()
    summary=load(root/'analysis_dual/summary.json')
    if summary['status']!='complete' or summary['retention']['status']!='archive_verified':
        raise ValueError('Analysis and retention must both finish before sealing')
    # Preserve interpretation, diagnostics, acquisition ledger, and executable provenance.
    for role in ROLES:
        for name in ROLE_KEEP:copy_checked(root/'analysis_dual'/role/name,target/'analysis_dual'/role/name)
    for name in ('summary.json','Dual_Phase_Overview.png'):
        copy_checked(root/'analysis_dual'/name,target/'analysis_dual'/name)
    for source in root.iterdir():
        if source.is_file() and source.suffix in ('.json','.txt') and source.name not in ('analysis_location.json','cleanup_state.json'):
            copy_checked(source,target/'capture_records'/source.name)
    copy_checked(root/'continuous/frames.jsonl',target/'capture_records/frames.jsonl')
    here=Path(__file__).parent
    for source in here.iterdir():
        if source.suffix in ('.py','.json','.txt','.bat'):copy_checked(source,target/'analysis_code'/source.name)
    files={}
    for p in sorted(target.rglob('*')):
        if p.is_file() and p.name!='archive_complete.json':
            rel=p.relative_to(target).as_posix();safe_file(target,rel)
            files[rel]=dict(bytes=p.stat().st_size,sha256=digest(p))
    raw_storage = load(root/'run_report.json').get('raw_storage') or {}
    packed = raw_storage.get('format') == 'Mono12Packed'
    seal=dict(status='complete',source_root=str(root),source_ledger_sha256=digest(root/'continuous/frames.jsonl'),
              settings_sha256=settings_hash,files=files,
              discarded_after_verification='None; the packed source remains in the capture directory' if packed
              else 'If requested, delete the local full TIFF stream and intermediate arrays after verification')
    atomic_json(target/'archive_complete.json',seal)
    atomic_json(root/'analysis_location.json',dict(archive_root=str(target),analysis_dir=str(target/'analysis_dual'),
                archive_seal_sha256=digest(target/'archive_complete.json')))
    return seal

def verify_archive(root,target,full=True):
    root=Path(root).resolve();target=Path(target).resolve()
    if target.is_relative_to(root) or root.is_relative_to(target):raise ValueError('Source/archive overlap')
    seal=load(target/'archive_complete.json');identity=load(target/'source_identity.json')
    expected=dict(source_root=str(root),source_ledger_sha256=digest(root/'continuous/frames.jsonl'))
    if identity!=expected or any(seal.get(k)!=v for k,v in expected.items()) or seal.get('status')!='complete':
        raise ValueError('Archive/source provenance mismatch')
    for name,record in seal['files'].items():
        p=safe_file(target,name)
        if not p.is_file() or p.stat().st_size!=record['bytes'] or (full and digest(p)!=record['sha256']):
            raise ValueError('Archive verification failed: '+name)
    a=load(target/'analysis_dual/summary.json');ret=load(target/'retention_dual/archive_summary.json')
    if a.get('status')!='complete' or ret.get('status')!='archive_verified':raise ValueError('Incomplete archive')
    if ret['source_ledger_sha256']!=expected['source_ledger_sha256']:raise ValueError('Retention source mismatch')
    for role in ROLES:
        if not ret['archived_phase_replay'][role] or any(not math.isfinite(x['max_error_rad']) or x['max_error_rad']>2e-5 for x in ret['archived_phase_replay'][role]):
            raise ValueError('Missing/failed archived phase replay')
    return seal

def local_analysis_dir(root):
    root=Path(root);pointer=root/'analysis_location.json'
    return Path(load(pointer)['analysis_dir']) if pointer.exists() else root/'analysis_dual'

def cleanup_local(root,target):
    root=Path(root).resolve();target=Path(target).resolve();state_path=root/'cleanup_state.json'
    report=load(root/'run_report.json')
    if (report.get('raw_storage') or {}).get('format') == 'Mono12Packed':
        raise ValueError('Cleanup is only available for legacy TIFF captures')
    state=load(state_path) if state_path.exists() else None
    seal=verify_archive(root,target,full=not(state and state.get('status')=='complete'))
    seal_hash=digest(target/'archive_complete.json')
    if state and (state['archive_seal_sha256']!=seal_hash or state['archive_root']!=str(target)):
        raise ValueError('Cleanup archive changed')
    atomic_json(root/'analysis_location.json',dict(archive_root=str(target),analysis_dir=str(target/'analysis_dual'),
                archive_seal_sha256=seal_hash))
    if state and state['status']=='complete':return state
    rows=[json.loads(x) for x in (root/'continuous/frames.jsonl').read_text(encoding='utf-8').splitlines()]
    expected_frames=int(report['plan']['expected_frames_per_camera'])
    if len(rows)!=2*expected_frames:raise ValueError('Cleanup ledger incomplete')
    raw=[]
    for role in ROLES:
        rr=[r for r in rows if r['role']==role]
        if len(rr)!=expected_frames or sorted(r['index'] for r in rr)!=list(range(expected_frames)):
            raise ValueError('Cleanup ledger index mismatch')
        for row in rr:
            expected=f"continuous/{role}/{row['index']:06d}.tiff"
            if row['file']!=expected:raise ValueError('Unexpected raw path')
            raw.append(safe_file(root,expected))
    # Refuse unrecognized data before deleting any image. Never recursively remove a user tree.
    for role in ROLES:
        folder=safe_file(root,f'continuous/{role}')
        if folder.exists() and set(folder.iterdir())-set(raw):raise ValueError('Unrecognized file in capture directory')
    allowed={root/'analysis_dual'/role/name for role in ROLES for name in ROLE_KEEP+ROLE_DISCARD}
    allowed.update(root/'analysis_dual'/name for name in ('summary.json','Dual_Phase_Overview.png'))
    analysis=safe_file(root,'analysis_dual')
    existing={p for p in analysis.rglob('*') if p.is_file()} if analysis.exists() else set()
    if existing-allowed:raise ValueError('Unrecognized local analysis file; no deletion')
    for p in existing:safe_file(root,p.relative_to(root))
    if not state and any(not p.is_file() for p in raw):raise ValueError('Source missing before cleanup began')
    state=dict(status='deleting',archive_root=str(target),archive_seal_sha256=seal_hash,
               source_ledger_sha256=seal['source_ledger_sha256'],raw_files=len(raw))
    atomic_json(state_path,state)  # Durable checkpoint BEFORE the first unlink.
    removed_bytes=0
    for p in raw+sorted(existing):
        if p.exists():removed_bytes+=p.stat().st_size;p.unlink()
    for role in ROLES:
        for p in (root/'continuous'/role,root/'analysis_dual'/role):
            if p.exists():p.rmdir()
    if analysis.exists():analysis.rmdir()
    state.update(status='complete',removed_bytes_this_attempt=removed_bytes,local_metadata_retained=True)
    atomic_json(state_path,state);return state
