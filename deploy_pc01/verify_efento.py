"""Read Efento API, EPICS telemetry and read-only access flags; never write a PV."""
import json
import math
import os
from pathlib import Path
import sys
import time
import urllib.request

os.environ.update(EPICS_CA_ADDR_LIST='127.0.0.1:6064',EPICS_CA_AUTO_ADDR_LIST='NO',
    EPICS_CA_SERVER_PORT='6064',EPICS_CA_REPEATER_PORT='6065')
from caproto.threading.client import Context

root=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(root))
from epics_server.ioc import decode
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def read(url):
    with opener.open(url,timeout=8) as response:return json.load(response)

source=read('http://127.0.0.1:5080/api/status')
state=read('http://127.0.0.1:8765/api/state')
env=state['environment']
assert state['read_only'] and not state['hardware_enabled']
assert env['connected'] and env['collector_alive'] and len(env['sensors'])==4
assert source['settings']['autostart'] is True
baseline=json.loads((root/'monitor-data/efento_before_update.json').read_text(encoding='utf-8-sig'))
assert source['health']['run_id']==baseline['collector_run_id']
assert source['counts']['samples']>=baseline['samples']
assert all(sensor['temperature_valid'] and sensor['humidity_valid'] for sensor in env['sensors'])
source_by_address={d['address']:d for d in source['devices']}
for sensor in env['sensors']:
    d=source_by_address[sensor['address']]
    if sensor['sample_time']==d['time_utc']:
        for reading in d['measurements']:
            if reading['name'] in ('temperature','humidity'):
                assert math.isclose(sensor[reading['name']],reading['value'],abs_tol=1e-6)

ctx=Context(timeout=5)
values={}
try:
    names=['MS:P01:EFENTO:CONNECTED','MS:P01:EFENTO:COLLECTOR_ALIVE','MS:P01:EFENTO:SNAPSHOT']
    for sensor in env['sensors']:
        names.extend('MS:P01:EFENTO:'+sensor['id']+':'+suffix for suffix in ('TEMP','RH','TEMP:VALID','RH:VALID','SAMPLE_TIME','STATUS'))
    for name,pv in zip(names,ctx.get_pvs(*names)):
        pv.wait_for_connection(timeout=5)
        assert int(pv.access_rights)==1,(name,pv.access_rights)
        data=pv.read(timeout=5).data
        values[name]=decode(data) if name.endswith(('STATUS','SNAPSHOT')) else data.tolist()
    for sensor in env['sensors']:
        prefix='MS:P01:EFENTO:'+sensor['id']+':'
        assert values[prefix+'TEMP:VALID']==[1] and values[prefix+'RH:VALID']==[1]
        if math.isclose(values[prefix+'SAMPLE_TIME'][0],sensor['sample_time'],abs_tol=.001):
            assert math.isclose(values[prefix+'TEMP'][0],sensor['temperature'],abs_tol=1e-5)
            assert math.isclose(values[prefix+'RH'][0],sensor['humidity'],abs_tol=1e-5)
finally:ctx.disconnect()
values['MS:P01:EFENTO:SNAPSHOT']=json.loads(values['MS:P01:EFENTO:SNAPSHOT'])
report=dict(time=time.time(),version=source['version'],autostart='user_login',read_only=True,
    collector_unchanged=True,collector_run_id=source['health']['run_id'],
    baseline_samples=baseline['samples'],current_samples=source['counts']['samples'],
    environment=env,ca=values,ca_read_only_pv_count=len(values))
(root/'monitor-data/efento_verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in report.items() if k not in ('environment','ca')}))
