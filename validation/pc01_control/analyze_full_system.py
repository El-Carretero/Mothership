"""Read-only assessment of saved pressure, DG transaction and camera records."""
import argparse,hashlib,json,sqlite3,statistics
from pathlib import Path
import numpy as np
import tifffile


def analyze(run):
    run=Path(run);s=json.loads((run/'result.json').read_text(encoding='utf-8'))
    report={k:s.get(k) for k in ['status','full_system_passed','targets_mbar','flow_limit_sccm',
        'started_utc','finished_utc','elapsed_s','hold_metrics','hold_passed','trigger_attempted',
        'trigger_guard','dg_trigger','dg_completion','capture_path','capture_counts',
        'saved_images_verified','pressure_recovered','recovery_confirmation_seconds',
        'stop_confirmed_both','engine_closed','errors','stop_errors']}
    report['run']=str(run);report['time_basis']='CPT host reception monotonic time relative to host DG command send; not measured valve or exposure edges'
    manifest_path=Path(s['capture_path'])/'experiment.json' if s.get('capture_path') else None
    m=json.loads(manifest_path.read_text(encoding='utf-8')) if manifest_path and manifest_path.exists() else None
    # Capture writes its journal even if a protection fault prevents a normal return.
    # The original trial summary's counters are only finalized on normal return.
    if m:
        report.update(dg_trigger=m.get('dg_trigger'),dg_completion=m.get('dg_completion'),
            capture_counts=m.get('captured_frames_by_role'),camera_status=m.get('status'),
            capture_error=m.get('capture_error'))
        report['capture_evidence_source']=str(manifest_path)
        report['original_summary_capture_fields']={k:s.get(k) for k in ('dg_commands','camera_commands','capture_counts','hold_passed')}
    session=Path(s['session_directory']);db=sqlite3.connect(f'{(session/"session.sqlite").as_uri()}?mode=ro',uri=True)
    trigger=(report.get('dg_trigger') or {}).get('sent_monotonic')
    plot={'time_basis':report['time_basis'],'channels':{}}
    report['pressure']={}
    for ch in (1,2):
        raw=db.execute('SELECT mono,value FROM pressure WHERE channel=? ORDER BY id',(ch,)).fetchall()
        gaps=np.diff([x[0] for x in raw]);q=db.execute('SELECT max(flow_requested),max(flow_acknowledged) FROM telemetry WHERE channel=?',(ch,)).fetchone()
        peak=max(raw,key=lambda x:x[1])
        r={'n':len(raw),'minimum_mbar':min(x[1] for x in raw),'maximum_mbar':peak[1],
           'maximum_rx_gap_s':float(max(gaps)), 'rate_hz':(len(raw)-1)/(raw[-1][0]-raw[0][0]),
           'maximum_requested_flow_sccm':q[0],'maximum_acknowledged_flow_sccm':q[1]}
        r['sample_quality_counts']=dict(db.execute('SELECT quality,count(*) FROM pressure WHERE channel=? GROUP BY quality',(ch,)).fetchall())
        if s.get('hold_completed') and s.get('hold_start_mono') is not None and s.get('hold_end_mono') is not None:
            a,b=s['hold_start_mono'],s['hold_end_mono'];held=[(t,v) for t,v in raw if a<=t<=b]
            target=s['targets_mbar'][ch-1]
            if len(held)>1:
                hgaps=np.diff([t for t,v in held]);values=[v for t,v in held]
                r['pretrigger_hold']={'seconds':b-a,'n':len(held),'mean_mbar':statistics.mean(values),
                    'min_mbar':min(values),'max_mbar':max(values),'maximum_rx_gap_s':float(max(hgaps)),
                    'passed':bool(max(abs(v-target) for v in values)<=1.5 and max(hgaps)<=1.
                                  and held[0][0]-a<=1. and b-held[-1][0]<=1.)}
        if trigger:
            limit={1:230.,2:530.}[ch]
            cross=next(((t,v) for t,v in raw if t>=trigger and v>=limit),None)
            r['peak_relative_trigger_s']=peak[0]-trigger
            r['first_limit_crossing']={'limit_mbar':limit,'relative_trigger_s':cross[0]-trigger,'value_mbar':cross[1]} if cross else None
            for name,a,b in [('pre_trigger',-5.,-.1),('scheduled_valve_interval',.05,.15),('first_second',0.,1.),('after_1_to_5_seconds',1.,5.)]:
                values=[v for t,v in raw if a<=t-trigger<=b]
                r[name]={'n':len(values),'mean':statistics.mean(values),'min':min(values),'max':max(values)} if values else None
            buckets={}
            for t,v in raw:
                x=t-trigger
                if -1<=x<=5:buckets.setdefault(round(x/.01),[]).append(v)
            plot['channels'][str(ch)]=[[i*.01,statistics.mean(v),min(v),max(v)] for i,v in sorted(buckets.items())]
        report['pressure'][str(ch)]=r
    report['pretrigger_hold_passed']=all(report['pressure'][str(ch)].get('pretrigger_hold',{}).get('passed',False) for ch in (1,2))
    report['protection_events']=[dict(zip(('wall_unix_s','level','source','message'),r)) for r in db.execute(
        "SELECT wall,level,source,message FROM events WHERE level IN ('ERROR','WARNING','CRITICAL') ORDER BY id").fetchall()]
    db.close()
    if m:
        path=Path(s['capture_path'])
        report['camera_status']=m['status'];report['camera_info']=m.get('camera_info')
        report['dg_settings']=m.get('dg_info');report['images']={}
        for role in ('nomarski','mach_zehnder'):
            shots=[r for r in m['shots'] if r['role']==role];means=[];spatial=[];peaks=[];checks=[]
            for row in shots:
                a=np.ascontiguousarray(tifffile.imread(path/row['raw_path']));means.append(float(a.mean()));spatial.append(float(a.std()));peaks.append(int(a.max()))
                digest=hashlib.sha256();digest.update(str(a.dtype).encode('ascii'));digest.update(json.dumps(list(a.shape)).encode('ascii'));digest.update(memoryview(a).cast('B'))
                checks.append(digest.hexdigest()==row['sha256_pixels'] and list(a.shape)==row['shape'] and str(a.dtype)==row['dtype'])
            report['images'][role]={'frames':len(shots),'shape':shots[0]['shape'] if shots else None,
                'pixel_checksum_shape_dtype_verified':bool(checks and all(checks)),
                'pixel_mean_range':[min(means),max(means)] if means else None,
                'spatial_std_range':[min(spatial),max(spatial)] if spatial else None,
                'pixel_max_range':[min(peaks),max(peaks)] if peaks else None,
                'frame_ids':[r['frame_id'] for r in shots]}
        report['saved_images_verified']=sum(r['frames'] for r in report['images'].values() if r['pixel_checksum_shape_dtype_verified'])
    (run/'verification.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (run/'pressure_plot_data.json').write_text(json.dumps(plot,separators=(',',':')),encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in ('camera_info','dg_settings')},ensure_ascii=True))
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('run',type=Path);analyze(p.parse_args().run)
