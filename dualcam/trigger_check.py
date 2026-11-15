"""Two real cameras: require five seconds without frames, then ONE manual edge.

This module never connects to or sends commands to DG645. It uses the SAME
capture-only adapter as the GUI and saves diagnostic data even on preparation
failure. It does not assert measured electrical delay or two-camera simultaneity.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import queue
import time
import traceback
import uuid

import numpy as np
import tifffile

from . import __version__
from .cameras import MantaPair, enumerate_cameras
from .storage import atomic_json, pixel_checksum


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--fps', type=float, default=50)
    p.add_argument('--frames', type=int, default=5)
    p.add_argument('--exposure-us', type=float, default=35)
    p.add_argument('--camera-id', action='append', help='Specify twice, Manta1 then Manta2 (outputs depend on the selected DG wiring profile)')
    p.add_argument('--output', type=Path, default=Path(__file__).resolve().parents[1]/'trigger_check_output')
    args = p.parse_args(argv)
    if not 1 <= args.fps <= 60 or not 1 <= args.frames <= 100 or not 0 < args.exposure_us <= 1e6:
        p.error('fps 1..60, frames 1..100, exposure-us >0 and <=1e6 required')
    folder = args.output/(datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+uuid.uuid4().hex[:6])
    folder.mkdir(parents=True)
    report = dict(app_version=__version__, status='preparing', dg_commands_sent=0,
                  manual_pulse_only=True, quiet_seconds=5, fps=args.fps,
                  requested_frames_per_camera=args.frames, saved=[], camera_info=None)
    pair = None
    result = 0
    images = []
    with (folder/'console.log').open('w', encoding='utf-8') as out:
        def log(message):
            print(message, flush=True)
            out.write(str(message)+'\n'); out.flush()
        try:
            log(f'Manta trigger check v{__version__} | output: {folder}')
            devices = enumerate_cameras()
            report['discovered'] = devices
            hardware = [c for c in devices if 'Simulator' not in c.get('model','') and
                        any(x in c.get('model','') for x in ('G-046B','G046B'))]
            for i,c in enumerate(hardware,1):
                log(f"[{i}] {c['id']} | {c['serial']} | {c['model']}")
            if args.camera_id:
                if len(args.camera_id) != 2: raise ValueError('Specify --camera-id exactly twice')
                selected = [next(c for c in hardware if c['id']==cid) for cid in args.camera_id]
            else:
                if len(hardware)!=2:
                    raise ValueError('Exactly two real Manta cameras are required; specify both --camera-id values if more are connected')
                selected = hardware
            configs = [dict(id=c['id'], serial=c['serial'], role=role, pixel_format='Mono12Packed',
                            exposure_us=args.exposure_us, gain_db=0, auto_pack_12bit=False)
                       for c,role in zip(selected,('nomarski','mach_zehnder'))]
            report['role_assignment'] = configs
            pair = MantaPair(configs,args.fps,args.frames)
            pair.__enter__()
            report['stage']='quiet_check'
            log('QUIET CHECK: do NOT press DG. Both cameras must deliver ZERO frames for 5 seconds.')
            pair.arm(quiet_seconds=5)
            report['quiet_check_passed']=True
            report['ready_monotonic']=time.monotonic()
            report['stage']='waiting_for_manual_pulse'
            log('READY: zero frames verified. Send ONE DG pulse manually now. Wait limit: 60 seconds.')
            first = None
            counts = dict(nomarski=0,mach_zehnder=0)
            deadline = time.monotonic()+60
            while any(n<args.frames for n in counts.values()):
                if time.monotonic()>deadline:
                    raise TimeoutError(f'No complete sequence after manual-trigger wait; received={counts}. No replacement trigger sent.')
                try: frame=pair.get(timeout=.05)
                except queue.Empty: continue
                if first is None:
                    first=time.monotonic()
                    report['first_frame_monotonic']=first
                    deadline=first+args.frames/args.fps+8
                images.append(frame)
                counts[frame['role']]+=1
            pair.check_errors()
            report.update(status='complete',received=counts)
        except (Exception,KeyboardInterrupt) as exc:
            result=130 if isinstance(exc,KeyboardInterrupt) else 1
            report.update(status='failed',error=str(exc),traceback=traceback.format_exc())
            log(report['traceback'])
        finally:
            if pair is not None:
                try: pair.__exit__(None,None,None)
                except Exception as exc:
                    report['close_error']=str(exc); report['status']='failed'; result=result or 1
                images.extend(pair.drain_pending())
                report['camera_info']=pair.info
                report['camera_health']=pair.health()
            # Save after stopping; this check isolates gating from disk throughput.
            try:
                for frame in images:
                    pixels=frame['image']
                    file=f"{frame['role']}_{frame['index']:06d}.tiff"
                    tifffile.imwrite(folder/file,pixels,photometric='minisblack')
                    if not np.array_equal(tifffile.imread(folder/file),pixels):
                        raise RuntimeError('TIFF readback mismatch: '+file)
                    row={k:v for k,v in frame.items() if k!='image'}
                    row.update(file=file,sha256_pixels=pixel_checksum(pixels))
                    report['saved'].append(row)
            except Exception as exc:
                report['save_error']=str(exc); report['status']='failed'; result=result or 1
            atomic_json(folder/'diagnostics.json',report)
            if result==0:
                log('PASS: quiet check and finite sequence passed. Electrical trigger delay/simultaneity are not measured.')
            log('Results: '+str(folder))
    return result


if __name__ == '__main__': raise SystemExit(main())
