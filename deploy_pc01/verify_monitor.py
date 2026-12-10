"""Read actual telemetry and verify that network control interfaces are read-only."""
import datetime
import json
import os
from pathlib import Path
import time
import sys
from uuid import uuid4
import urllib.request
import urllib.error

os.environ.update(EPICS_CA_ADDR_LIST='127.0.0.1:6064',EPICS_CA_AUTO_ADDR_LIST='NO',EPICS_CA_SERVER_PORT='6064',EPICS_CA_REPEATER_PORT='6065')
from caproto.threading.client import Context

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from app_core import INIT_TRACE
report={'checked_at_kst':datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).isoformat()}
def get(path):
    with urllib.request.urlopen('http://127.0.0.1:8765'+path,timeout=8) as response:
        return json.load(response)

state=get('/api/state')
assert state['read_only'] and not state['simulated'] and not state['hardware_enabled']
assert time.time()-state['time']<3
report['state']=state
report['pvs']=get('/api/pvs')
ctx=Context(timeout=5)
try:
    names=['SYS:READ_ONLY','SYS:SIMULATED','SYS:HEARTBEAT','CH1:MFC:FLOW:RBV','CH1:MFC:VALID','CH2:MFC:FLOW:RBV','CH2:MFC:VALID','DG:CONNECTED','CAM1:DISCOVERED','CAM2:DISCOVERED']
    report['ca']={}
    for name,pv in zip(names,ctx.get_pvs(*['MS:P01:'+name for name in names])):
        pv.wait_for_connection(timeout=5)
        # Access-right flags must contain READ only. Never issue a write against hardware.
        assert int(pv.access_rights)==1,(name,pv.access_rights)
        report['ca'][name]={'value':pv.read(timeout=5).data.tolist(),'access_rights':int(pv.access_rights)}
finally: ctx.disconnect()

# Non-actuating lease request must be rejected before any EPICS write.
request=urllib.request.Request('http://127.0.0.1:8765/api/commands',data=json.dumps(dict(id=str(uuid4()),client=str(uuid4()),action='claim')).encode(),headers={'Content-Type':'application/json'})
try:
    urllib.request.urlopen(request,timeout=5)
    raise AssertionError('Read-only API accepted a command')
except urllib.error.HTTPError as exc:
    assert exc.code==403
    report['http_command_rejected']=exc.code

entries=[json.loads(line) for line in (root/'monitor-data/read_only_wire.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
tx=[row for row in entries if row['direction'].startswith('TX')]
assert tx
for row in tx:
    if row['direction']=='TX': assert row['data']['ascii']=='#RF1\r',row
    elif row['direction']=='TX_QUERY': assert row['data'] in ('*IDN?','TSRC?','BURM?','BURC?','BURP?','DLAY? 2','DLAY? 3'),row
    elif row['direction']=='TX_DISCOVERY': assert row['data']=='4211000200000001',row
    elif row['direction']=='TX_CPT_INIT':
        assert row['device'] in ('cpt1','cpt2') and row['data']['baud']==4800,row
        assert row['data']['hex']==bytes.fromhex(INIT_TRACE[row['data']['index']][1]).hex(),row
    else: raise AssertionError(row)
report['audit']={'tx_count':len(tx),'only_allowed_monitor_traffic':True,
    'cpt_init_commands':sum(row['direction']=='TX_CPT_INIT' for row in tx),'output_commands':0,'camera_acquisitions':0}
path=root/'monitor-data/verification.json'
path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(report,ensure_ascii=True,indent=2))
