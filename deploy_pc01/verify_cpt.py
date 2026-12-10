"""Observe live CPT values through CA/HTTP for 30 seconds; never writes a PV."""
import datetime
import json
import os
from pathlib import Path
import sys
import time
import urllib.request

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from app_core import INIT_TRACE
os.environ.update(EPICS_CA_ADDR_LIST='127.0.0.1:6064',EPICS_CA_AUTO_ADDR_LIST='NO',EPICS_CA_SERVER_PORT='6064',EPICS_CA_REPEATER_PORT='6065')
from caproto.threading.client import Context

report={'checked_at_kst':datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).isoformat(),'observations':[]}
ctx=Context(timeout=5)
try:
    names=[f'CH{ch}:CPT:{field}' for ch in (1,2) for field in ('P','AGE','VALID')]
    pvs=dict(zip(names,ctx.get_pvs(*['MS:P01:'+name for name in names])))
    for pv in pvs.values():
        pv.wait_for_connection(timeout=5)
        assert int(pv.access_rights)==1
    for _ in range(30):
        with urllib.request.urlopen('http://127.0.0.1:8765/api/state',timeout=5) as response:
            state=json.load(response)
        assert state['read_only'] and not state['simulated'] and time.time()-state['time']<3
        row={'time':state['time'],'channels':{}}
        for ch in (1,2):
            dev=state['devices'][f'cpt{ch}']
            channel=state['channels'][str(ch)]
            ca={field:float(pvs[f'CH{ch}:CPT:{field}'].read(timeout=5).data[0]) for field in ('P','AGE','VALID')}
            assert dev['status']=='RECEIVING' and dev['sample_count']>0
            assert channel['pressure'] is not None and 0<=channel['pressure_age']<1
            assert ca['VALID']==1 and 0<=ca['AGE']<1
            raw=bytes.fromhex(dev['raw'])
            assert len(raw)==6 and raw[:2] in (b'\x79\x00',b'\x7a\xff')
            expected=0.0 if raw[:2]==b'\x79\x00' else 1000.0-.1*((raw[3]<<8)+(255-raw[4]))
            assert abs(expected-channel['pressure'])<.0001
            assert abs(ca['P']-channel['pressure'])<.11
            row['channels'][str(ch)]={'http_pressure':channel['pressure'],'ca':ca,'raw':dev['raw'],
                'sample_count':dev['sample_count'],'time':dev['time'],'bad_bytes':dev['bad_bytes'],'quality':dev['quality']}
        report['observations'].append(row)
        time.sleep(1)
    report['last_state']=state
finally: ctx.disconnect()

report['channels']={}
for ch in ('1','2'):
    rows=[row['channels'][ch] for row in report['observations']]
    delta=rows[-1]['sample_count']-rows[0]['sample_count']
    assert delta>100 and rows[-1]['time']>rows[0]['time']
    report['channels'][ch]={'sample_delta':delta,'pressure_min':min(r['http_pressure'] for r in rows),
        'pressure_max':max(r['http_pressure'] for r in rows),'max_ca_age':max(r['ca']['AGE'] for r in rows),
        'resync_byte_delta':rows[-1]['bad_bytes']-rows[0]['bad_bytes'],'valid_checks':len(rows)}

since=float((root/'monitor-data/cpt_test_start_epoch.txt').read_text(encoding='utf-8-sig'))
entries=[]
for path in (root/'monitor-data').glob('read_only_wire.jsonl*'):
    for line in path.read_text(encoding='utf-8').splitlines():
        row=json.loads(line)
        if row['time']>=since and row['direction'].startswith('TX'): entries.append(row)
entries.sort(key=lambda row:row['time'])
setup={name:[] for name in ('cpt1','cpt2')}
for row in entries:
    direction=row['direction']
    if direction=='TX_CPT_INIT':
        assert row['device'] in setup and row['data']['baud']==4800
        setup[row['device']].append(row['data'])
    elif direction=='TX': assert row['data']['ascii']=='#RF1\r'
    elif direction=='TX_QUERY': assert row['data'] in ('*IDN?','TSRC?','BURM?','BURC?','BURP?','DLAY? 2','DLAY? 3')
    elif direction=='TX_DISCOVERY': assert row['data']=='4211000200000001'
    else: raise AssertionError(row)
for name,frames in setup.items():
    assert len(frames)==len(INIT_TRACE)==38,(name,len(frames))
    for index,(frame,(_,expected)) in enumerate(zip(frames,INIT_TRACE)):
        assert frame['index']==index and frame['hex']==bytes.fromhex(expected).hex()
        assert frame['serial']==state['devices'][name]['serial']
baseline=json.loads((root/'monitor-data/before_cpt_init.json').read_text(encoding='utf-8-sig'))
assert baseline['devices']['dg645']['readback']==state['devices']['dg645']['readback']
report['audit']={'cpt1_setup_commands':38,'cpt2_setup_commands':38,'allowed_tx_count':len(entries),
    'mfc_output_commands':0,'dg_setting_or_trigger_commands':0,'camera_acquisition_commands':0,'dg_settings_unchanged':True}
(root/'monitor-data/cpt_verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({key:value for key,value in report.items() if key not in ('observations','last_state')},indent=2))
