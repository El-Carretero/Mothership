import subprocess
import sys
from uuid import uuid4
import pytest
from fastapi.testclient import TestClient
from epics_server.gateway import create_app


def lan_app(tmp_path):
    return create_app(tmp_path,prefix='MS:P01:',read_only=True,
        allowed_hosts=['127.0.0.1','localhost','10.70.15.156'],allowed_clients=['10.70.14.0/23'])


def test_lab_viewer_gets_status_metadata_but_no_commands_or_experiment_files(tmp_path):
    with TestClient(lan_app(tmp_path),base_url='http://10.70.15.156:8765',client=('10.70.14.128',12000)) as client:
        result=client.get('/api/pvs')
        assert result.status_code==200 and result.json()['read_only']
        assert result.json()['command_pv'] is None
        for action in ('start','run','stop','apply','fault','claim'):
            assert client.post('/api/commands',json={'id':str(uuid4()),'client':str(uuid4()),'action':action}).status_code==403
        for path in ('/api/runs','/api/commands/'+str(uuid4())):
            assert client.get(path).status_code==403
        assert client.post('/api/recipes/validate',json={}).status_code==403
        assert client.get('/api/pvs',headers={'Host':'evil.invalid'}).status_code==403


def test_clients_outside_lab_cannot_spoof_forwarded_headers(tmp_path):
    with TestClient(lan_app(tmp_path),base_url='http://10.70.15.156:8765',client=('192.0.2.20',12000)) as client:
        for headers in ({},{'X-Forwarded-For':'10.70.14.128'},{'Forwarded':'for=127.0.0.1'}):
            assert client.get('/api/pvs',headers=headers).status_code==403


def test_loopback_viewer_remains_available(tmp_path):
    with TestClient(lan_app(tmp_path),base_url='http://127.0.0.1:8765',client=('127.0.0.1',12000)) as client:
        assert client.get('/api/pvs').status_code==200


def test_simulated_controls_cannot_be_exposed_to_lan(tmp_path):
    with pytest.raises(ValueError):create_app(tmp_path,allowed_clients=['10.70.14.0/23'])
    result=subprocess.run([sys.executable,'-m','epics_server','--simulate','--web-host','0.0.0.0',
        '--allow-host','10.70.15.156','--allow-client-subnet','10.70.14.0/23'],capture_output=True,timeout=5)
    assert result.returncode==2
