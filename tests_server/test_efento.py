import copy
import io
import json
from types import SimpleNamespace
import pytest
from caproto import AccessRights
from epics_server.efento import EfentoBridge
from epics_server.monitor_ioc import MonitorIOC

NOW=1796555000.
ADDRESS='28:2C:02:42:1B:C0'

def bridge():
    return EfentoBridge(dict(sensors=[dict(address=ADDRESS,label='Entrance')]))

def payload():
    return dict(version='2.2.2',demo=False,server_time=NOW,
        health=dict(alive=True,scanner='scanning',updated=NOW,saved=20,last_commit=NOW,dropped=0,rejected=0),
        counts=dict(samples=9700),alarms=[],settings=dict(offline_s=90,stale_multiplier=3,private='DO_NOT_FORWARD'),
        google_sheets={'secret':'DO_NOT_FORWARD'},remote_access={'private':'DO_NOT_FORWARD'},
        devices=[dict(address=ADDRESS,label='Entrance',last_seen=NOW-5,last_new=NOW-600,time_utc=NOW-600,
            time_source='received_fw5',period_s=900,quality='verified',status='ok',battery_ok=True,rssi=-60,
            measurements=[dict(name='temperature',value=20.22,status='ok',unit='°C'),
                          dict(name='humidity',value=49.,status='ok',unit='% RH')])])

def test_15_minute_measurements_remain_valid_and_private_fields_are_projected_out():
    b=bridge();b.accept(payload(),NOW)
    state=b.snapshot(NOW)
    assert state['status']=='OK' and state['collector_alive'] and state['records']==9700
    sensor=state['sensors'][0]
    assert sensor['temperature']==20.22 and sensor['humidity']==49
    assert sensor['sample_age']==600 and sensor['sample_time']==NOW-600
    assert 'DO_NOT_FORWARD' not in json.dumps(state) and 'DO_NOT_FORWARD' not in json.dumps(b.payload)

@pytest.mark.parametrize('mutation,expected',[
    (lambda p:p['health'].update(alive=False),'COLLECTOR_OFFLINE'),
    (lambda p:p['health'].update(updated=NOW-31),'COLLECTOR_OFFLINE'),
    (lambda p:p['health'].update(storage_error='disk full'),'STORAGE_ERROR'),
    (lambda p:p['devices'][0].update(last_seen=NOW-91),'OFFLINE'),
    (lambda p:p['devices'][0].update(last_new=NOW-2701),'STALE'),
    (lambda p:p['devices'][0].update(quality='unverified'),'UNVERIFIED'),
    (lambda p:p['devices'][0].update(last_new=NOW+20),'STALE'),
])
def test_faults_invalidate_sensor_values(mutation,expected):
    b=bridge();p=payload();mutation(p);b.accept(p,NOW)
    sensor=b.snapshot(NOW)['sensors'][0]
    assert sensor['status']==expected
    assert sensor['temperature'] is None and sensor['humidity'] is None
    assert not sensor['temperature_valid'] and not sensor['humidity_valid']

def test_source_loss_and_old_snapshots_cannot_leave_fresh_values():
    b=bridge();b.accept(payload(),NOW)
    assert b.snapshot(NOW+16)['sensors'][0]['temperature'] is None
    b.error='TimeoutError'
    assert not b.snapshot(NOW)['connected']
    assert b.snapshot(NOW)['sensors'][0]['temperature'] is None
    b.accept(payload(),NOW)
    assert b.snapshot(NOW)['sensors'][0]['temperature']==20.22

def test_sensor_values_require_units_finite_numbers_and_per_metric_validity():
    b=bridge();p=payload();p['devices'][0]['measurements'][0]['value']=float('nan')
    b.accept(p,NOW);s=b.snapshot(NOW)['sensors'][0]
    assert s['temperature'] is None and s['humidity']==49 and s['status']=='SENSOR_ERROR'
    p['devices'][0]['measurements'][0].update(value=68,unit='°F')
    p['devices'][0]['measurements'][1]['value']=101
    b.accept(p,NOW);s=b.snapshot(NOW)['sensors'][0]
    assert s['temperature'] is None and s['humidity'] is None

@pytest.mark.parametrize('url',['http://10.70.15.156:5080/api/status','http://localhost:5080/api/status',
    'http://127.0.0.1:5080/api/control','https://127.0.0.1:5080/api/status',
    'http://user:password@127.0.0.1:5080/api/status','http://127.0.0.1:5080/api/status?x=1'])
def test_bridge_rejects_other_networks_and_control_endpoints(url):
    with pytest.raises(ValueError): EfentoBridge(dict(url=url,sensors=[dict(address=ADDRESS)]))

def test_poll_is_get_only_without_proxy_redirect_or_admin_credentials(monkeypatch):
    b=bridge();calls=[]
    def open_request(request,timeout):
        calls.append(request)
        return io.BytesIO(json.dumps(payload()).encode())
    b.opener=SimpleNamespace(open=open_request)
    monkeypatch.setattr('epics_server.efento.time.time',lambda:NOW)
    b.poll()
    assert len(calls)==1 and calls[0].method=='GET' and calls[0].data is None
    assert calls[0].full_url=='http://127.0.0.1:5080/api/status'
    assert not any('token' in key.lower() or 'authorization' in key.lower() for key in calls[0].headers)
    assert b.snapshot(NOW)['connected']

def test_mock_or_wrong_version_is_never_presented_as_real_data():
    for changes in (dict(demo=True),dict(version='3.0.0'),dict(server_time=NOW+20)):
        b=bridge();p=payload();p.update(changes)
        with pytest.raises(ValueError):b.accept(p,NOW)
        assert not b.snapshot(NOW)['connected']

def test_sensor_pvs_have_stable_ids_and_are_all_read_only():
    ioc=MonitorIOC(SimpleNamespace(efento=bridge()),prefix='MS:P01:')
    assert 'MS:P01:EFENTO:282C02421BC0:TEMP' in ioc.pvdb
    assert 'MS:P01:EFENTO:282C02421BC0:RH:VALID' in ioc.pvdb
    for name,pv in ioc.pvdb.items():
        assert pv.check_access('localhost','test')==AccessRights.READ,name

def test_eight_sensors_fit_snapshot_pv_capacity():
    b=EfentoBridge(dict(sensors=[dict(address=f'28:2C:02:42:1B:{i:02X}',label='가'*80) for i in range(8)]))
    p=payload();p['devices']=[dict(copy.deepcopy(p['devices'][0]),address=s['address'],label=s['label']) for s in b.sensors]
    b.accept(p,NOW)
    assert len(json.dumps(b.snapshot(NOW),ensure_ascii=True).encode())<16384
