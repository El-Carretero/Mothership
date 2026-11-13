r"""Long offline validation. Never connects to real cameras or a real DG645.

Requires the SDK's VmbPy wrapper for native in-memory pixel transformations.
Temporary synthetic images are removed after each cycle. Only reports remain.
Usage: .venv\Scripts\python.exe tools\soak_validation.py --minutes 45 --output validation
"""
from __future__ import annotations
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import threading
import time
import traceback
from unittest.mock import patch
from datetime import datetime, timezone

ROOT = Path(__file__).absolute().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests_dualcam')]
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import numpy as np
from dualcam.config import default_config
from dualcam.engine import CaptureError, run_capture, run_analysis
from dualcam.storage import load_manifest, read_image, pixel_checksum, Experiment
from hardware_simulator import simulated_hardware


def memory_mb():
    try:
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 if sys.platform != 'darwin' else 1024**2)
    except ImportError:
        return None


def source_hash():
    digest = hashlib.sha256()
    for path in sorted((ROOT/'dualcam').glob('*.py')):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def config(folder, *, fmt='TIFF', pixel='Mono12Packed', duration=10, fps=60):
    cfg = default_config()
    cfg.update(backend='hardware', output_root=str(folder))
    cfg['acquisition'].update(file_format=fmt, duration_s=duration, fps=fps, auto_analyze=False)
    for camera, identity in zip(cfg['cameras'], ('a','b')):
        camera.update(id=identity, pixel_format=pixel, serial='serial-'+identity)
    return cfg


def verify_raw(path, cameras, expect_complete):
    manifest = load_manifest(path)
    assert manifest['reference_sequence_validated'] == expect_complete, manifest['status']
    total_bytes = 0
    for row in manifest['shots']:
        raw = read_image(path/row['raw_path'])
        expected = cameras[0 if row['role']=='nomarski' else 1].expected_hashes[row['frame_id']-1000]
        assert pixel_checksum(raw) == expected == row['sha256_pixels']
        total_bytes += raw.nbytes
    return manifest, total_bytes


def capture_cycle(folder, name, emit):
    fmt = 'PNG' if name == 'png' else ('NPY' if name == 'npy' else 'TIFF')
    pixel = 'Mono8' if name == 'mono8' else ('Mono12' if name == 'mono12' else 'Mono12Packed')
    duration = 2 if name == 'png' else (10 if name in ('max','npy','mono8','mono12','overflow') else .4)
    fps = 15 if name == 'png' else 60
    cfg = config(folder, fmt=fmt, pixel=pixel, duration=duration, fps=fps)
    fault = name if name in ('id_gap','incomplete','timestamp_reversal','missing_first','missing_last') else None
    expected_failure = bool(fault or name in ('overflow','uncertain_trigger'))
    cancelled = name == 'cancel'
    cancel = threading.Event()
    def event(item):
        emit(item)
        if cancelled and item.get('type') == 'progress' and item['stage'] == 'capture' and item['current'] >= 9:
            cancel.set()
    native_save = Experiment.save_frame
    def slow_save(*args, **kwargs):
        time.sleep(.04)  # An intentionally inadequate disk, not an idle delay.
        return native_save(*args, **kwargs)
    began = time.monotonic()
    with simulated_hardware(fault=fault, fault_index=8, seed=hash(name)%100) as (cameras, instrument):
        if name == 'uncertain_trigger':
            instrument.disconnect_after_trigger = True
        with patch.object(Experiment, 'save_frame', slow_save if name == 'overflow' else native_save):
            try:
                path = run_capture(cfg, event, cancel)
                assert not expected_failure, 'Expected failure was not detected: '+name
            except CaptureError as exc:
                assert expected_failure, repr(exc)
                path = exc.experiment_path
        assert instrument.shots == 1
        assert instrument.commands.count('*TRG') == 1
        assert all(c.stopped and not c.opened and c.producer_error is None for c in cameras)
        manifest, size = verify_raw(path, cameras, not (expected_failure or cancelled))
        expected_status = 'failed' if expected_failure else ('cancelled' if cancelled else 'complete')
        assert manifest['status'] == expected_status, manifest
        diag = json.loads((path/'diagnostics.json').read_text())
        assert diag['dg_trace'] and diag['camera_info']['sdk_version']
    return path, cfg, dict(name=name, status=manifest['status'], frames=len(manifest['shots']),
                          raw_bytes_verified=size, seconds=time.monotonic()-began,
                          peak_rss_mb=memory_mb(), threads=threading.active_count())


def verify_full_analysis(path, cfg, emit):
    began = time.monotonic()
    before = load_manifest(path)
    raw_checksums = [r['sha256_pixels'] for r in before['shots']]
    run_analysis(path, cfg['analysis'], emit, threading.Event())
    manifest = load_manifest(path)
    assert manifest['analysis_status'] == 'complete', manifest.get('analysis_error_count')
    assert [r['sha256_pixels'] for r in manifest['shots']] == raw_checksums
    y,x = np.indices((580,780))
    profile = np.exp(-((x-390)/100)**2 - ((y-290)/120)**2)
    max_rms = 0
    analyzed = 0
    for row in manifest['shots']:
        if row['index']==0:
            assert 'analysis_path' not in row
            continue
        assert row['analysis_status'] == 'complete'
        with np.load(path/row['analysis_path'], allow_pickle=False) as arrays:
            mask = arrays['valid_mask']
            phase = arrays['phase_rad']
            truth = (.7 + .001*row['index']) * profile
            rms = float(np.sqrt(np.mean((phase[mask]-truth[mask])**2)))
            max_rms = max(max_rms, rms)
            assert rms < .01, (row['index'],rms)
            meta=json.loads(str(arrays['metadata_json']))
            np.testing.assert_allclose(arrays['density_cm3'][mask],phase[mask]*meta['density_cm3_per_rad'],rtol=2e-6)
        for filename in row['analysis_files'].values():
            assert (path/filename).stat().st_size > 0
        analyzed += 1
        emit({'type':'verify_analysis','current':analyzed,'total':1200})
    assert analyzed == 1200
    return dict(name='full_1200_analysis',frames=analyzed,max_phase_rms_rad=max_rms,
                seconds=time.monotonic()-began,peak_rss_mb=memory_mb(),status='complete')


def gui_cycle(folder):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QCoreApplication, QEvent
    from dualcam.gui import MainWindow
    from dualcam.storage import atomic_json
    app = QApplication.instance() or QApplication([])
    cfg=config(folder, duration=.2)
    settings=Path(folder)/'gui_settings.json'
    atomic_json(settings,cfg)
    window=MainWindow(settings_file=settings,output=folder)
    dialogs=[]
    began=time.monotonic()
    with simulated_hardware() as (cameras,instrument), patch('dualcam.gui.QMessageBox.warning',side_effect=lambda *args:dialogs.append(str(args[-1]))):
        window.start_capture()
        while window.worker is not None:
            app.processEvents()
            if time.monotonic()-began>30:
                raise RuntimeError('GUI worker timeout')
            time.sleep(.005)
        assert not dialogs, dialogs
        assert window.manifest['status']=='complete'
        assert window.indices==list(range(13))
        assert instrument.shots==1
        for index in (0,1,6,12,2):
            window.shot_number.setValue(index)
            app.processEvents()
            assert window.shot_number.value()==index
            assert all(window.panes[r]['raw'].original is not None for r in ('nomarski','mach_zehnder'))
        assert all(c.stopped for c in cameras)
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
    app.processEvents()
    return app,dict(name='native_GUI',status='complete',frames=26,seconds=time.monotonic()-began,peak_rss_mb=memory_mb())


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--minutes',type=float,default=45)
    p.add_argument('--output',type=Path,default=Path('validation'))
    p.add_argument('--skip-full-analysis',action='store_true')
    args=p.parse_args()
    args.output.mkdir(parents=True,exist_ok=True)
    began=time.monotonic()
    last_report=began
    last_event={}
    records=[]
    app=None
    started=datetime.now(timezone.utc).isoformat()
    source=source_hash()
    def progress(event):
        nonlocal last_report,last_event
        last_event=event
        now=time.monotonic()
        if now-last_report>=30:
            summary=dict(type='heartbeat',elapsed_s=round(now-began,1),completed_cycles=len(records),
                         event=event,peak_rss_mb=memory_mb(),threads=threading.active_count())
            print(json.dumps(summary),flush=True)
            (args.output/'progress.json').write_text(json.dumps(summary,indent=2))
            last_report=now
    def record(row):
        records.append(row)
        with (args.output/'cycles.jsonl').open('a') as f:
            f.write(json.dumps(row)+'\n')
        print(json.dumps(dict(type='cycle',number=len(records),**row)),flush=True)
    exit_code=0
    failure=None
    try:
        with tempfile.TemporaryDirectory(prefix='manta-audit-') as folder:
            path,cfg,row=capture_cycle(folder,'max',progress)
            record(row)
            if not args.skip_full_analysis:
                record(verify_full_analysis(path,cfg,progress))
        sequence=['npy','mono8','mono12','png','id_gap','incomplete','timestamp_reversal',
                  'missing_first','missing_last','cancel','overflow','uncertain_trigger','gui','max']
        cycle=0
        while time.monotonic()-began < args.minutes*60:
            name=sequence[cycle%len(sequence)]
            with tempfile.TemporaryDirectory(prefix='manta-audit-') as folder:
                if name=='gui':
                    app,row=gui_cycle(folder)
                else:
                    _,_,row=capture_cycle(folder,name,progress)
                record(row)
            cycle+=1
            progress({'type':'between_cycles','next':sequence[cycle%len(sequence)]})
        assert source_hash()==source,'Application source changed during the soak'
    except Exception:
        failure=traceback.format_exc()
        exit_code=1
        print(failure,flush=True)
    finally:
        summary=dict(started_utc=started,ended_utc=datetime.now(timezone.utc).isoformat(),
                     elapsed_s=time.monotonic()-began,requested_minutes=args.minutes,
                     passed=not failure,failures=failure,source_sha256=source,
                     completed_cycles=len(records),frames_verified=sum(r.get('frames',0) for r in records),
                     raw_bytes_verified=sum(r.get('raw_bytes_verified',0) for r in records),
                     peak_rss_mb=memory_mb(),python=platform.python_version(),platform=platform.platform(),
                     hardware_accessed=False)
        (args.output/'summary.json').write_text(json.dumps(summary,indent=2))
        print(json.dumps(dict(type='summary',**summary)),flush=True)
        if app is not None:
            from PySide6.QtCore import QCoreApplication,QEvent
            app.closeAllWindows()
            QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
            app.processEvents()
    return exit_code


if __name__=='__main__':
    raise SystemExit(main())
