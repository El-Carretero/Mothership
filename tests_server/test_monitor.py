import io
import json
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from caproto import AccessRights
from app_core import ChannelConfig
from epics_server.gateway import create_app
from epics_server.monitor import ReadOnlyNEX, MonitorRuntime, dg_query
from epics_server.monitor_ioc import MonitorIOC


def test_mfc_writes_rejected_before_transport_open(monkeypatch):
    transport = ReadOnlyNEX(ChannelConfig(), None)
    monkeypatch.setattr(transport,'open',lambda: pytest.fail('Blocked command opened serial port'))
    for command in ('SS1 0','SF1 0','SF1 1','RF2','RF1\r#SF1 1'):
        with pytest.raises(PermissionError): transport.exchange(command,threading.Event())


def test_dg_only_known_queries_can_reach_socket():
    sent=[]
    sock=SimpleNamespace(sendall=sent.append)
    for query in ('*TRG','TSRC 5','DLAY 2,0,0','*IDN?\n*TRG','INSR?'):
        with pytest.raises(PermissionError): dg_query(sock,io.BytesIO(b'OK\n'),query)
    assert sent == []
    assert dg_query(sock,io.BytesIO(b'SRS,DG645,010597,1.19.118\n'),'*IDN?').startswith('SRS,DG645')
    assert sent == [b'*IDN?\n']


def test_monitor_ioc_has_no_writable_pvs():
    group=MonitorIOC(None,prefix='MS:P01:')
    assert not any('CMD:' in name or 'STOP:REQUEST' in name for name in group.pvdb)
    for pv in group.pvdb.values():
        assert pv.check_access('localhost','test') == AccessRights.READ


def test_readonly_api_rejects_commands_without_ca(tmp_path):
    with TestClient(create_app(tmp_path,prefix='MS:P01:',read_only=True)) as client:
        for action in ('claim','connect','apply','start','stop','run','fault'):
            payload=dict(id=str(uuid4()),client=str(uuid4()),action=action)
            if action in ('connect','apply','start','fault'): payload['channel']=1
            if action=='apply': payload['settings']={'manual':10}
            if action=='run': payload['recipe']={}
            if action=='fault': payload['fault']='pressure loss'
            result=client.post('/api/commands',json=payload)
            assert result.status_code==403,result.text
        assert client.get('/api/pvs').json()['command_pv'] is None


def test_monitor_does_not_claim_output_off_or_fresh_pressure(tmp_path):
    config=tmp_path/'config.json'
    config.write_text(json.dumps(dict(channels=[dict(index=i,nex_serial=f'n{i}',cpt_serial=f'c{i}',mfc_channel=1) for i in (1,2)],cameras=['a','b'])))
    runtime=MonitorRuntime(tmp_path/'data',config,start_workers=False)
    try:
        runtime._update('cpt1',connected=False,error='Missing driver')
        runtime._update('mfc1',connected=True,value=0,time=1)
        runtime._update('cpt1',connected=True,value=12,time=1)
        state=runtime.snapshot()
        assert 'error' not in state['devices']['cpt1']
        assert state['read_only'] and not state['simulated']
        ch=state['channels']['1']
        assert ch['pressure'] is None and ch['flow_actual'] is None
        assert not ch['stop_confirmed'] and not ch['flow_valid']
        assert ch['flow_requested'] is None and ch['flow_acknowledged'] is None
    finally: runtime.close()
