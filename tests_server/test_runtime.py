import json
import time
from hashlib import sha256
from uuid import uuid4
import pytest
from epics_server.models import Command, Recipe
from epics_server.runtime import Runtime
from epics_server.journal import Journal
from epics_server.analysis_worker import analyze_run
from epics_server.simulation import pack12, unpack12
import numpy as np


def wait_for(check, timeout=20):
    deadline = time.monotonic()+timeout
    while time.monotonic()<deadline:
        value = check()
        if value: return value
        time.sleep(.05)
    raise AssertionError('Timed out waiting for condition')


@pytest.fixture
def rig(tmp_path):
    runtime = Runtime(tmp_path, simulate=True, lease_seconds=120)
    runtime.test_client = str(uuid4())
    runtime.submit(dict(id=str(uuid4()), client=runtime.test_client, action='claim'))
    yield runtime
    runtime.close()


def send(rig, action, **fields):
    raw = dict(id=str(uuid4()), client=rig.test_client, action=action, **fields)
    receipt = rig.submit(raw)
    if action != 'run':
        receipt = wait_for(lambda:(r if (r:=rig.journal.get(raw['id']))['status'] not in ('accepted','running') else None))
    return receipt, raw


def connect(rig):
    for ch in (1,2): assert send(rig,'connect',channel=ch)[0]['status']=='completed'
    wait_for(lambda: all(rig.snapshot()['channels'][str(i)].get('state')=='IDLE' for i in (1,2)))


def await_run(rig, raw):
    return wait_for(lambda:(r if (r:=rig.journal.get(raw['id']))['status'] not in ('accepted','running') else None),60)


def test_hardware_and_unknown_fields_rejected(tmp_path):
    with pytest.raises(ValueError): Runtime(tmp_path,simulate=False)
    with pytest.raises(ValueError): Recipe(backend='hardware')
    with pytest.raises(ValueError): Recipe(start_ms=16,cycles=2)
    with pytest.raises(ValueError): Recipe(pressure_targets_mbar=[[float('nan'),2]])
    with pytest.raises(ValueError): Command(id=uuid4(),client=uuid4(),action='start',channel=1,settings={})
    image=np.arange(4096,dtype=np.uint16).reshape(64,64)
    np.testing.assert_array_equal(image,unpack12(pack12(image),64,64))


def test_durable_deduplication_and_no_restart_replay(tmp_path):
    journal=Journal(tmp_path/'commands.sqlite')
    command=Command(id=uuid4(),client=uuid4(),action='run',recipe=Recipe())
    first,fresh=journal.reserve(command)
    assert fresh and first['status']=='accepted'
    assert journal.reserve(command)[1] is False
    changed=command.model_copy(update={'action':'claim','recipe':None})
    with pytest.raises(ValueError):journal.reserve(changed)
    journal.close()
    journal=Journal(tmp_path/'commands.sqlite')
    assert journal.reserve(command)[0]['status']=='interrupted'
    journal.close()


def test_lease_exclusion_and_watchdog(rig):
    result=rig.submit(dict(id=str(uuid4()),client=str(uuid4()),action='claim'))
    assert result['status']=='rejected'
    connect(rig)
    send(rig,'apply',channel=1,settings=dict(mode='MANUAL',target=2,manual=30))
    send(rig,'start',channel=1)
    wait_for(lambda:rig.snapshot()['channels']['1']['state']=='RUNNING')
    with rig.lock:rig.lease_until=time.monotonic()-.1
    wait_for(lambda:rig.owner is None)
    wait_for(lambda:rig.snapshot()['channels']['1']['stop_confirmed'])
    assert rig.snapshot()['channels']['1']['state'] in ('IDLE','FAULT')


def test_stop_invalidates_already_accepted_start(rig):
    connect(rig)
    with rig.lock:
        raw=dict(id=str(uuid4()),client=rig.test_client,action='start',channel=1)
        rig.submit(raw)
        rig.submit(dict(id=str(uuid4()),client=rig.test_client,action='stop'))
    result=wait_for(lambda:(r if (r:=rig.journal.get(raw['id']))['status']=='rejected' else None))
    assert 'STOP' in result['message']
    wait_for(lambda:rig.snapshot()['channels']['1']['stop_confirmed'])


def test_capture_reuses_pressure_sequence_and_checks_raw_data(rig):
    connect(rig)
    receipt,raw=send(rig,'run',recipe=Recipe().model_dump())
    assert await_run(rig,raw)['status']=='completed'
    root=rig.runs_dir/rig.run['id']
    cycle=next(root.glob('condition-*/cycle-*'))
    report=json.loads((cycle/'run_report.json').read_text(encoding='utf-8'))
    assert report['saved']=={'nomarski':202,'mach_zehnder':202}
    assert report['pressure_before_valve_mbar']
    assert report['camera_start']['sent_monotonic']<report['valve_start']['sent_monotonic']
    assert len([e for e in report['dg_trace'] if 'stage' in e])==2
    assert report['raw_storage']['finalized'] is True
    entries=[json.loads(x) for x in (cycle/'continuous/frames.jsonl').read_text(encoding='utf-8').splitlines()]
    with (cycle/'continuous/frames.packed').open('rb') as stream:
        for entry in entries:
            stream.seek(entry['offset_bytes'])
            assert sha256(stream.read(entry['length_bytes'])).hexdigest()==entry['sha256_packed']
    assert rig.submit(raw)['status']=='completed'
    assert len(list(rig.runs_dir.iterdir()))==1
    analysis=analyze_run(str(root),'test-analysis')
    assert analysis['results']==2
    assert len(list((root/'analysis/test-analysis').glob('*.npz')))==2


@pytest.mark.parametrize('fault', ['camera loss','disk failure','trigger uncertain'])
def test_capture_fault_never_retries_trigger(rig, fault):
    connect(rig)
    send(rig,'fault',channel=1,fault=fault)
    receipt,raw=send(rig,'run',recipe=Recipe(pressure_control=False).model_dump())
    assert await_run(rig,raw)['status']=='failed'
    root=rig.runs_dir/rig.run['id']
    report=json.loads(next(root.glob('condition-*/cycle-*/run_report.json')).read_text(encoding='utf-8'))
    triggers=[e for e in report['dg_trace'] if 'stage' in e]
    assert len([e for e in triggers if e['stage']=='camera_start'])==1
    assert len([e for e in triggers if e['stage']=='valves'])==(1 if fault=='trigger uncertain' else 0)
    assert report['finite_burst_may_continue_after_failure']==(fault=='trigger uncertain')
    assert rig.submit(raw)['status']=='failed'


def test_stop_during_reference_and_pressure_loss(rig):
    connect(rig)
    receipt,raw=send(rig,'run',recipe=Recipe(pressure_control=False,reference_seconds=2).model_dump())
    wait_for(lambda:rig.run and rig.run.get('received',{}).get('nomarski',0)>5)
    send(rig,'stop')
    assert await_run(rig,raw)['status']=='stopped'
    report=json.loads(next((rig.runs_dir/rig.run['id']).glob('condition-*/cycle-*/run_report.json')).read_text(encoding='utf-8'))
    assert not report.get('valve_start')
    wait_for(lambda:all(rig.snapshot()['channels'][str(i)]['stop_confirmed'] for i in (1,2)))
    send(rig,'fault',channel=1,fault='pressure loss')
    wait_for(lambda:rig.snapshot()['channels']['1']['pressure'] is None)
    receipt,raw=send(rig,'run',recipe=Recipe().model_dump())
    assert await_run(rig,raw)['status'] in ('rejected','failed')


def test_independent_capture_keeps_manual_control_and_scans_two_delays(rig):
    connect(rig)
    receipt,raw=send(rig,'run',recipe=Recipe(pressure_control=False,cycles=2,reference_seconds=.5).model_dump())
    wait_for(lambda:rig.run and rig.run.get('received',{}).get('nomarski',0)>2)
    assert send(rig,'apply',channel=1,settings=dict(mode='MANUAL',manual=20,target=2))[0]['status']=='completed'
    assert send(rig,'start',channel=1)[0]['status']=='completed'
    assert await_run(rig,raw)['status']=='completed'
    assert rig.run['completed_cycles']==2
    assert rig.snapshot()['channels']['1']['state']=='RUNNING'
    reports=[json.loads(path.read_text(encoding='utf-8')) for path in sorted((rig.runs_dir/rig.run['id']).glob('condition-*/cycle-*/run_report.json'))]
    assert [r['plan']['probe_delay_ms'] for r in reports]==[0,.5]
    assert all(r['saved']=={'nomarski':217,'mach_zehnder':217} for r in reports)


def test_stop_still_stops_outputs_when_command_database_fails(rig,monkeypatch):
    connect(rig)
    send(rig,'apply',channel=1,settings=dict(mode='MANUAL',manual=30,target=2))
    send(rig,'start',channel=1)
    wait_for(lambda:rig.snapshot()['channels']['1']['state']=='RUNNING')
    def unavailable(command): raise OSError('Injected command journal disk failure')
    monkeypatch.setattr(rig.journal,'reserve',unavailable)
    with pytest.raises(OSError):rig.submit(dict(id=str(uuid4()),client=rig.test_client,action='stop'))
    wait_for(lambda:rig.snapshot()['channels']['1']['stop_confirmed'])
