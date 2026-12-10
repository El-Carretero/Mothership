"""Real loopback CA + HTTP integration; no hardware addresses or SDKs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4
import httpx
import pytest


@pytest.fixture(scope='module')
def service(tmp_path_factory):
    root=tmp_path_factory.mktemp('transport')
    log=(root/'server.log').open('w',encoding='utf-8')
    process=subprocess.Popen([sys.executable,'-m','epics_server','--simulate',
        '--data-dir',str(root),'--port','8775','--ca-port','6074'],stdout=log,stderr=subprocess.STDOUT)
    client=httpx.Client(base_url='http://127.0.0.1:8775',timeout=8)
    deadline=time.monotonic()+20
    try:
        while time.monotonic()<deadline:
            if process.poll() is not None: raise AssertionError((root/'server.log').read_text(encoding='utf-8'))
            try:
                if client.get('/api/state').status_code==200: break
            except httpx.HTTPError: pass
            time.sleep(.2)
        else: raise AssertionError('Service startup timed out')
        yield client,root
    finally:
        (root/'SHUTDOWN').touch()
        try:process.wait(timeout=30)
        except subprocess.TimeoutExpired:process.terminate();process.wait(10)
        client.close();log.close()
        assert process.returncode == 0
        assert 'Traceback' not in (root/'server.log').read_text(encoding='utf-8')


def test_real_ca_roundtrip_and_access_rules(service,monkeypatch):
    http,root=service
    client=str(uuid4())
    def command(action,**fields):
        raw=dict(id=str(uuid4()),client=client,action=action,**fields)
        response=http.post('/api/commands',json=raw)
        assert response.status_code==202,response.text
        return response.json(),raw
    result,_=command('start',channel=1)
    assert result['status']=='rejected'
    assert command('claim')[0]['status']=='completed'
    for ch in (1,2):command('connect',channel=ch)
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        snapshot=http.get('/api/state').json()
        if all(snapshot['channels'][str(i)]['stop_confirmed'] for i in (1,2)):break
        time.sleep(.1)
    assert snapshot['simulated'] and not snapshot['hardware_enabled']
    monkeypatch.setenv('EPICS_CA_ADDR_LIST','127.0.0.1:6074')
    monkeypatch.setenv('EPICS_CA_AUTO_ADDR_LIST','NO')
    monkeypatch.setenv('EPICS_CA_SERVER_PORT','6074')
    monkeypatch.setenv('EPICS_CA_REPEATER_PORT','6075')
    from caproto.sync.client import read,write
    assert read('MS:SIM:SYS:SIMULATED',timeout=3).data[0]==1
    assert read('MS:SIM:CH1:MFC:STOP_CONFIRMED',timeout=3).data[0]==1
    value,raw=command('apply',channel=1,settings={'mode':'MANUAL','target':2,'manual':25})
    deadline=time.monotonic()+5
    while time.monotonic()<deadline:
        result=http.get('/api/commands/'+raw['id']).json()
        if result['status']=='completed':break
        time.sleep(.1)
    assert result['status']=='completed'
    assert http.post('/api/commands',json=raw).json()['status']=='completed'
    command('start',channel=1)
    time.sleep(.5)
    write('MS:SIM:STOP:REQUEST',1,notify=True,timeout=3)
    deadline=time.monotonic()+6
    while time.monotonic()<deadline:
        if read('MS:SIM:CH1:MFC:STOP_CONFIRMED',timeout=3).data[0]:break
        time.sleep(.1)
    else:raise AssertionError('EPICS STOP not confirmed')
    assert http.post('/api/recipes/validate',json={'backend':'hardware'}).status_code==422
    assert http.post('/api/commands',json=raw,headers={'origin':'https://external.invalid'}).status_code==403
    assert http.get('/api/state',headers={'host':'external.invalid'}).status_code==403
    assert http.get('/api/runs/not-a-uuid').status_code==422
    result,raw=command('run',recipe={'name':'한글 경로 EPICS 촬영', 'pressure_control':False})
    deadline=time.monotonic()+12
    while time.monotonic()<deadline:
        result=http.get('/api/commands/'+raw['id']).json()
        if result['status'] in ('completed','rejected','failed'):break
        time.sleep(.1)
    assert result['status']=='completed',result
    detail=http.get('/api/runs/'+result['run_id']).json()
    assert detail['recipe']['name']=='한글 경로 EPICS 촬영'
    command('release')


def test_server_requires_simulation_flag():
    result=subprocess.run([sys.executable,'-m','epics_server'],capture_output=True,timeout=5)
    assert result.returncode==2 and b'--simulate' in result.stderr
