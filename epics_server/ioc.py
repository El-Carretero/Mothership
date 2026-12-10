import asyncio
import json
import numpy as np
from caproto import ChannelType
from caproto.server import PVGroup, pvproperty, SubGroup
from .models import encode


def decode(value):
    if isinstance(value, str): return value.rstrip('\x00')
    if isinstance(value, bytes): return value.rstrip(b'\x00').decode('utf-8')
    return bytes(value).rstrip(b'\x00').decode('utf-8')


class ChannelPVs(PVGroup):
    pressure = pvproperty(name='CPT:P', value=0., read_only=True, units='mbar')
    age = pvproperty(name='CPT:AGE', value=0., read_only=True, units='s')
    valid = pvproperty(name='CPT:VALID', value=0, read_only=True)
    flow = pvproperty(name='MFC:FLOW:RBV', value=0., read_only=True, units='sccm')
    requested = pvproperty(name='MFC:FLOW:REQUESTED', value=0., read_only=True)
    ack = pvproperty(name='MFC:FLOW:ACK', value=0., read_only=True)
    state = pvproperty(name='STATE', value='OFFLINE', max_length=80, read_only=True)
    stopped = pvproperty(name='MFC:STOP_CONFIRMED', value=0, read_only=True)


class MothershipIOC(PVGroup):
    state = pvproperty(name='SYS:SNAPSHOT', value='{}', max_length=32768, read_only=True)
    results = pvproperty(name='CMD:RESULTS', value='{}', max_length=32768, read_only=True)
    submit = pvproperty(name='CMD:SUBMIT', value='', max_length=8192)
    lookup = pvproperty(name='CMD:LOOKUP', value='', max_length=40)
    result = pvproperty(name='CMD:LOOKUP:RESULT', value='{}', max_length=2048, read_only=True)
    stop = pvproperty(name='STOP:REQUEST', value=0)
    heartbeat = pvproperty(name='SYS:HEARTBEAT', value=0, read_only=True)
    simulated = pvproperty(name='SYS:SIMULATED', value=1, read_only=True)
    run_state = pvproperty(name='RUN:STATE', value='IDLE', max_length=80, read_only=True)
    run_id = pvproperty(name='RUN:ID', value='', max_length=40, read_only=True)
    run_progress = pvproperty(name='RUN:PROGRESS', value=0., read_only=True)
    ch1 = SubGroup(ChannelPVs, prefix='CH1:')
    ch2 = SubGroup(ChannelPVs, prefix='CH2:')

    def __init__(self, runtime, **kwargs):
        self.runtime = runtime
        super().__init__(**kwargs)

    @submit.putter
    async def submit(self, instance, value):
        raw = json.loads(decode(value))
        await asyncio.to_thread(self.runtime.submit, raw)
        await self.results.write(encode(self.runtime.journal.recent()))
        return ''

    @lookup.putter
    async def lookup(self, instance, value):
        from uuid import UUID
        key = str(UUID(decode(value)))
        await self.result.write(encode(self.runtime.journal.get(key) or {}))
        return key

    @stop.putter
    async def stop(self, instance, value):
        if value: await asyncio.to_thread(self.runtime.stop, 'EPICS STOP PV')
        return 0

    @heartbeat.scan(period=.2)
    async def heartbeat(self, instance, async_lib):
        state = await asyncio.to_thread(self.runtime.snapshot)
        await self.state.write(encode(state))
        await self.simulated.write(int(state.get('simulated',False)))
        await self.results.write(encode(self.runtime.journal.recent()))
        await instance.write((int(instance.value)+1) % 2_000_000_000)
        for index, group in ((1,self.ch1),(2,self.ch2)):
            ch = state['channels'].get(str(index), {})
            for pv, key in ((group.pressure,'pressure'),(group.age,'pressure_age'),(group.flow,'flow_actual'),
                            (group.requested,'flow_requested'),(group.ack,'flow_acknowledged')):
                await pv.write(ch.get(key) if ch.get(key) is not None else float('nan'))
            await group.valid.write(int(ch.get('pressure') is not None and ch.get('pressure_age') is not None and 0 <= ch['pressure_age'] <= 1))
            await group.state.write(ch.get('state','OFFLINE'))
            await group.stopped.write(int(ch.get('stop_confirmed',False)))
        run = state.get('run') or {}
        await self.run_state.write(run.get('phase',run.get('status','IDLE')))
        await self.run_id.write(run.get('id',''))
        await self.run_progress.write(run.get('completed_cycles',0)/max(1,run.get('total_cycles',1)))
