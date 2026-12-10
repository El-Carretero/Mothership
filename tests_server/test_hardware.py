import copy
import json
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from app_core import ChannelConfig,save_configs
from epics_server.hardware import HardwareRuntime,HardwareProfile
from epics_server.hardware_models import HardwareCommand,sign_command,verify_command
from epics_server.gateway import create_app,CAClient

KEY='test-only-operator-key-32-characters-long'

@pytest.fixture
def profile(tmp_path):
    monitor=dict(channels=[dict(index=i,nex_serial=f'n{i}',cpt_serial=f'c{i}',mfc_channel=1) for i in (1,2)],cameras=['camera1','camera2'],dg645={'host':'127.0.0.1'})
    (tmp_path/'monitor.json').write_text(json.dumps(monitor))
    save_configs(tmp_path/'channels.json',[ChannelConfig(index=i,enabled=i<3,mfc_channel=1,nex_serial=f'n{i}',cpt_serial=f'c{i}',flow_unit='SCCM',flow_max=2000,scan_max_flow=2000) for i in (1,2,3)])
    (tmp_path/'profile.json').write_text(json.dumps(dict(monitor_config='monitor.json',channels_config='channels.json',camera_roles=dict(nomarski='camera1',mach_zehnder='camera2'))))
    return HardwareProfile(tmp_path/'profile.json')

class Monitor:
    def __init__(self,*args,**kwargs):self.workers=[];self.closed=False
    def snapshot(self):return dict(channels={},devices={})
    def close(self):self.closed=True

class Engine:
    def __init__(self,*args,**kwargs):
        assert kwargs['demo'] is False
        self.calls=[];self.closed=threading.Event();self.close_error='';self.store=SimpleNamespace(failed=threading.Event())
        self.views={i:dict(state='OFFLINE',pressure=200. if i==1 else 500.,pressure_age=0.,flow_actual=0.,flow_age=0.,stop_confirmed=True) for i in (1,2)}
    def request(self,action,ch=None,**payload):
        self.calls.append((action,ch,payload));future=Future()
        if action=='connect':self.views[ch]['state']='IDLE'
        if action in ('start','scan'):self.views[ch]['state']='RUNNING' if action=='start' else 'SCANNING'
        if action=='apply':self.views[ch].update(payload)
        if action in ('stop_all','stop'):
            for i in (1,2) if ch is None else (ch,):self.views[i]['state']='IDLE'
        future.set_result(None);return future
    def snapshot(self):return copy.deepcopy(self.views)
    def recent_events(self):return []
    def shutdown(self,**kwargs):self.closed.set()

@pytest.fixture
def rig(tmp_path,profile):
    runtime=HardwareRuntime(tmp_path/'data',profile,KEY,engine_factory=Engine,monitor_factory=Monitor)
    yield runtime
    runtime.close()

def signed(client,action,**fields):
    body=HardwareCommand(id=uuid4(),client=client,action=action,**fields).model_dump(mode='json')
    return dict(body,_proof=sign_command(body,KEY))

def send(rig,client,action,**fields):
    raw=signed(client,action,**fields);result=rig.submit(raw)
    until=time.monotonic()+3
    while result['status'] in ('accepted','running') and time.monotonic()<until:
        time.sleep(.01);result=rig.journal.get(raw['id'])
    return result

def arm(rig):
    client=uuid4();assert send(rig,client,'claim')['status']=='completed'
    assert send(rig,client,'arm',confirmed=True)['status']=='completed'
    return client

def history(rig):
    now=time.monotonic()
    with rig.lock:rig.history.extend((now-60+i*.1,200.,500.) for i in range(601))

def test_startup_has_no_engine_or_outputs_and_profiles_pin_limits(rig):
    assert rig.engine is None and not rig.armed and rig.monitor
    assert [c.flow_max for c in rig.profile.configs[:2]]==[1500,1500]
    assert [c.high_pressure_limit for c in rig.profile.configs[:2]]==[230,530]
    with pytest.raises(PermissionError):rig.submit(dict(id=str(uuid4()),client=str(uuid4()),action='arm',confirmed=True))

def test_arm_handoff_start_and_stop_require_separate_commands(rig):
    original=rig.monitor;client=arm(rig)
    assert original.closed and rig.monitor is None and rig.armed
    assert not any(c[0]=='start' for c in rig.engine.calls)
    assert send(rig,client,'apply',channel=1,settings=dict(mode='MANUAL',manual=1500,target=200))['status']=='completed'
    assert send(rig,client,'start',channel=1)['status']=='completed'
    assert send(rig,uuid4(),'stop')['status']=='completed'
    assert not rig.armed and rig.engine.calls[-1][0]=='stop_all'
    assert send(rig,client,'start',channel=1)['status']=='rejected'
    assert send(rig,client,'disarm')['status']=='completed'
    assert rig.monitor and rig.engine is None

def test_foreign_lease_tamper_and_bounds(rig):
    client=arm(rig)
    assert send(rig,uuid4(),'claim')['status']=='rejected'
    assert send(rig,uuid4(),'start',channel=1)['status']=='rejected'
    raw=signed(client,'start',channel=1);raw['channel']=2
    with pytest.raises(PermissionError):rig.submit(raw)
    with pytest.raises(ValueError):signed(client,'apply',channel=1,settings={'manual':1501})
    assert send(rig,client,'apply',channel=1,settings={'target':230})['status']=='rejected'

def test_feedback_fault_and_lease_loss_stop_both(rig):
    client=arm(rig);send(rig,client,'start',channel=1)
    rig.engine.views[1]['pressure_age']=5
    time.sleep(.25)
    assert not rig.armed and rig.engine.calls[-1][0]=='stop_all'
    rig.engine.views[1]['pressure_age']=0
    assert send(rig,client,'arm',confirmed=True)['status']=='completed'
    rig.lease_until=time.monotonic()-1;time.sleep(.25)
    assert rig.owner is None and not rig.armed

def test_trigger_blocked_without_full_target_history(rig):
    client=arm(rig)
    result=send(rig,client,'trigger',shot={},confirmed=True)
    assert result['status']=='rejected' and '60 seconds' in result['message']
    assert rig.run is None
    history(rig);rig.trigger_guard(rig.epoch,HardwareCommand(id=uuid4(),client=client,action='trigger',shot={},confirmed=True).shot)
    with rig.lock:rig.history[-1]=(time.monotonic(),205.,500.)
    with pytest.raises(RuntimeError,match='target band'):rig.trigger_guard(rig.epoch,HardwareCommand(id=uuid4(),client=client,action='trigger',shot={},confirmed=True).shot)

def test_uncertain_trigger_never_replayed_and_always_stops(rig):
    calls=[]
    class DG:
        def __init__(self,*a):self.last_trigger=None
        def connect(self):pass
        def configure(self,cfg):return {'verified':True}
        def fire_once(self,before_trigger):
            before_trigger();calls.append('pulse');self.last_trigger={'status':'uncertain'};raise TimeoutError('Lost acknowledgement')
        def close(self):pass
    rig.dg_factory=DG;client=arm(rig);history(rig)
    raw=signed(client,'trigger',shot={},confirmed=True);rig.submit(raw)
    until=time.monotonic()+3
    while (not rig.run or rig.run['status']=='running') and time.monotonic()<until:time.sleep(.01)
    rig.capture_thread.join(1)
    result=rig.submit(raw)
    assert result['status']=='failed' and calls==['pulse'] and not rig.armed
    assert rig.run['dg_trigger']['status']=='uncertain'
    assert (rig.runs_dir/raw['id']/'record.json').is_file()

def test_partial_camera_failure_preserves_manifest_and_stop(rig):
    def capture(cfg,emit,cancel,**hooks):
        hooks['before_trigger']();root=__import__('pathlib').Path(cfg['output_root'])/'partial';root.mkdir(parents=True)
        (root/'experiment.json').write_text(json.dumps(dict(status='failed',captured_frames_by_role={'nomarski':4,'mach_zehnder':3})))
        emit(dict(type='experiment',path=str(root)));raise OSError('Camera interrupted')
    rig.capture=capture;client=arm(rig);history(rig)
    result=send(rig,client,'capture',shot={},confirmed=True)
    assert result['status']=='failed' and not rig.armed
    assert rig.run['captured_frames_by_role']=={'nomarski':4,'mach_zehnder':3}

def test_api_requires_https_key_and_signs_command(tmp_path,monkeypatch):
    sent=[]
    monkeypatch.setattr(CAClient,'submit',lambda self,body:sent.append(body) or {'id':body['id'],'status':'accepted'})
    app=create_app(tmp_path,prefix='MS:P01:',operator_key=KEY)
    payload=dict(id=str(uuid4()),client=str(uuid4()),action='stop')
    with TestClient(app,base_url='https://testserver') as client:
        assert client.post('/api/commands',json=payload).status_code==401
        headers={'Authorization':'Bearer '+KEY}
        assert client.post('/api/commands',json=payload,headers={**headers,'Origin':'http://testserver'}).status_code==403
        assert client.post('/api/commands',json=payload,headers=headers).status_code==202
        assert verify_command(sent[0],KEY).action=='stop'
        assert client.post('/api/commands',json={**payload,'action':'run'},headers=headers).status_code==422
    with TestClient(app) as client:assert client.post('/api/commands',json=payload,headers=headers).status_code==403

def test_arming_failure_restores_passive_monitor(rig):
    class Broken(Engine):
        def request(self,action,*args,**kwargs):
            if action=='connect':raise OSError('MFC not responding')
            return super().request(action,*args,**kwargs)
    rig.engine_factory=Broken;client=uuid4();send(rig,client,'claim')
    assert send(rig,client,'arm',confirmed=True)['status']=='rejected'
    assert not rig.armed and rig.engine is None and rig.monitor

def test_real_ca_hardware_ioc_signed_gateway_roundtrip(tmp_path,profile,monkeypatch):
    import os,subprocess,sys
    root=__import__('pathlib').Path(__file__).resolve().parents[1]
    env=dict(os.environ,PYTHONPATH=str(root)+';'+str(root/'tests_server'),
        EPICS_CA_ADDR_LIST='127.0.0.1:6084',EPICS_CA_AUTO_ADDR_LIST='NO',EPICS_CA_SERVER_PORT='6084',
        EPICS_CAS_SERVER_PORT='6084',EPICS_CA_REPEATER_PORT='6085',EPICS_CAS_AUTO_BEACON_ADDR_LIST='NO',
        EPICS_CAS_BEACON_ADDR_LIST='127.0.0.1:6085')
    for k,v in env.items():
        if k.startswith('EPICS_'):monkeypatch.setenv(k,v)
    code='''
import asyncio,sys
from pathlib import Path
from epics_server.ca_context import ManagedContext
from epics_server.hardware_ioc import HardwareIOC
from test_hardware import HardwareRuntime,HardwareProfile,Engine,Monitor,KEY
root=Path(sys.argv[1])
runtime=HardwareRuntime(root/'data',HardwareProfile(root/'profile.json'),KEY,engine_factory=Engine,monitor_factory=Monitor)
async def serve():
    context=ManagedContext(HardwareIOC(runtime,prefix='MS:P01:').pvdb,interfaces=['127.0.0.1'])
    task=asyncio.create_task(context.run())
    try:
        while not (root/'STOP').exists():
            if task.done():await task
            await asyncio.sleep(.1)
    finally:
        await context.close_listeners();task.cancel();await asyncio.gather(task,return_exceptions=True)
try:asyncio.run(serve())
finally:runtime.close()
'''
    with (tmp_path/'ca.log').open('w',encoding='utf-8') as log:
        proc=subprocess.Popen([sys.executable,'-c',code,str(tmp_path)],env=env,stdout=log,stderr=log)
        try:
            with TestClient(create_app(tmp_path/'data',prefix='MS:P01:',operator_key=KEY),base_url='https://testserver') as http:
                for _ in range(15):
                    response=http.get('/api/state')
                    if response.status_code==200:break
                    time.sleep(.2)
                assert response.status_code==200,(tmp_path/'ca.log').read_text()
                assert response.json()['control_capable'] and not response.json()['armed']
                headers={'Authorization':'Bearer '+KEY};client=str(uuid4())
                for action,fields in [('claim',{}),('arm',{'confirmed':True}),('stop',{})]:
                    payload=dict(id=str(uuid4()),client=client,action=action,**fields)
                    result=http.post('/api/commands',json=payload,headers=headers)
                    assert result.status_code==202,result.text
                    for _ in range(30):
                        receipt=http.get('/api/commands/'+payload['id'],headers=headers).json()
                        if receipt.get('status') not in ('accepted','running'):break
                        time.sleep(.1)
                    assert receipt['status']=='completed',receipt
                from caproto.sync.client import read
                assert read('MS:P01:SYS:SIMULATED',timeout=3).data[0]==0
                assert read('MS:P01:EFENTO:CONNECTED',timeout=3).data[0]==0
        finally:
            (tmp_path/'STOP').touch();proc.wait(15)
        assert proc.returncode==0
    assert 'Traceback' not in (tmp_path/'ca.log').read_text()
