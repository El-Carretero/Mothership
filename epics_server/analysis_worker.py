"""Offline worker; called in a separate process, never the IOC event loop."""
import json
from hashlib import sha256
from pathlib import Path
import numpy as np
from PIL import Image
from dualcam.analysis import analyze_pair
from shared_io import atomic_json
from .simulation import unpack12


def read_frame(cycle, entry):
    with (cycle / 'continuous/frames.packed').open('rb') as stream:
        stream.seek(entry['offset_bytes'])
        payload = stream.read(entry['length_bytes'])
    if sha256(payload).hexdigest() != entry['sha256_packed']:
        raise IOError('Frame checksum mismatch')
    return unpack12(payload, entry['width'], entry['height'])


def analyze_run(run, revision):
    root = Path(run)
    target = root / 'analysis' / revision
    target.mkdir(parents=True, exist_ok=False)
    summaries = []
    for cycle in sorted(root.glob('condition-*/cycle-*')):
        report = json.loads((cycle / 'run_report.json').read_text(encoding='utf-8'))
        if report['status'] != 'complete': continue
        entries = [json.loads(row) for row in (cycle/'continuous/frames.jsonl').read_text(encoding='utf-8').splitlines()]
        for role in ('nomarski', 'mach_zehnder'):
            rows = [row for row in entries if row['role'] == role]
            # Explicit representative-frame analysis; raw full streams remain intact.
            reference, shot = read_frame(cycle, rows[0]), read_frame(cycle, rows[-1])
            result = analyze_pair(reference, shot, {'carrier_x':1/12, 'carrier_y':1/80,
                'filter_radius':.035, 'nomarski_mode':'ideal_reference_arm'}, role)
            name = cycle.parent.name+'_'+cycle.name+'_'+role
            np.savez_compressed(target/(name+'.npz'), phase_rad=result['phase_rad'],
                density_cm3=result['density_cm3'], valid_mask=result['valid_mask'])
            phase = np.nan_to_num(result['phase_rad'])
            scaled = np.clip((phase+.1)/1.*255, 0, 255).astype(np.uint8)
            Image.fromarray(scaled).save(target/(name+'.png'))
            summary = dict(name=name, role=role, reference_frame=rows[0]['frame_id'],
                shot_frame=rows[-1]['frame_id'], source_sha256=rows[-1]['sha256_packed'],
                metadata=result['metadata'], image=name+'.png')
            atomic_json(target/(name+'.json'), summary)
            summaries.append(summary)
    if not summaries: raise ValueError('No complete cycle available for analysis')
    atomic_json(target/'index.json', dict(revision=revision, simulated=True,
        scope='representative_last_frame_per_completed_cycle', results=summaries))
    return dict(revision=revision, results=len(summaries))
