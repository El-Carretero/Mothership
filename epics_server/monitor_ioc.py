"""Every PV is read-only. Command and STOP PVs are deliberately absent."""
import asyncio
from caproto.server import PVGroup, pvproperty, SubGroup
from .ioc import ChannelPVs
from .models import encode


class MonitorChannelPVs(ChannelPVs):
    flow_valid = pvproperty(name='MFC:VALID', value=0, read_only=True)


class EfentoSensorPVs(PVGroup):
    temperature = pvproperty(name='TEMP', value=float('nan'), units='degC', read_only=True)
    humidity = pvproperty(name='RH', value=float('nan'), units='percent', read_only=True)
    temperature_valid = pvproperty(name='TEMP:VALID', value=0, read_only=True)
    humidity_valid = pvproperty(name='RH:VALID', value=0, read_only=True)
    status = pvproperty(name='STATUS', value='WAITING', max_length=40, read_only=True)
    sample_time = pvproperty(name='SAMPLE_TIME', value=float('nan'), units='s UTC', read_only=True)
    sample_age = pvproperty(name='AGE', value=float('nan'), units='s', read_only=True)
    rssi = pvproperty(name='RSSI', value=float('nan'), units='dBm', read_only=True)
    battery = pvproperty(name='BATTERY_OK', value=-1, read_only=True)


class MonitorIOC(PVGroup):
    state = pvproperty(name='SYS:SNAPSHOT', value='{}', max_length=32768, read_only=True)
    heartbeat = pvproperty(name='SYS:HEARTBEAT', value=0, read_only=True)
    simulated = pvproperty(name='SYS:SIMULATED', value=0, read_only=True)
    read_only = pvproperty(name='SYS:READ_ONLY', value=1, read_only=True)
    dg_connected = pvproperty(name='DG:CONNECTED', value=0, read_only=True)
    dg_idn = pvproperty(name='DG:IDN', value='', max_length=120, read_only=True)
    cam1 = pvproperty(name='CAM1:DISCOVERED', value=0, read_only=True)
    cam2 = pvproperty(name='CAM2:DISCOVERED', value=0, read_only=True)
    efento_state = pvproperty(name='EFENTO:SNAPSHOT', value='{}', max_length=16384, read_only=True)
    efento_connected = pvproperty(name='EFENTO:CONNECTED', value=0, read_only=True)
    efento_alive = pvproperty(name='EFENTO:COLLECTOR_ALIVE', value=0, read_only=True)
    efento_records = pvproperty(name='EFENTO:RECORDS', value=0., read_only=True)
    ch1 = SubGroup(MonitorChannelPVs, prefix='CH1:')
    ch2 = SubGroup(MonitorChannelPVs, prefix='CH2:')

    def __init__(self, runtime, **kwargs):
        self.runtime = runtime
        super().__init__(**kwargs)
        self.efento_sensors = {}
        bridge = getattr(runtime,'efento',None)
        for sensor in bridge.sensors if bridge else []:
            group = EfentoSensorPVs(prefix=self.prefix+'EFENTO:'+sensor['id']+':')
            self.efento_sensors[sensor['id']] = group
            self.pvdb.update(group.pvdb)

    @heartbeat.scan(period=.5)
    async def heartbeat(self, instance, async_lib):
        state = await asyncio.to_thread(self.runtime.snapshot)
        await self.state.write(encode(state))
        await instance.write((int(instance.value)+1) % 2_000_000_000)
        for index, group in ((1,self.ch1),(2,self.ch2)):
            ch = state['channels'][str(index)]
            for pv, key in ((group.pressure,'pressure'),(group.age,'pressure_age'),(group.flow,'flow_actual'),
                            (group.requested,'flow_requested'),(group.ack,'flow_acknowledged')):
                await pv.write(ch[key] if ch[key] is not None else float('nan'))
            await group.valid.write(int(ch['pressure'] is not None))
            await group.flow_valid.write(int(ch['flow_valid']))
            await group.state.write(ch['state'])
        dg = state['devices']['dg645']
        await self.dg_connected.write(int(dg['connected']))
        await self.dg_idn.write(dg.get('readback',{}).get('*IDN?',''))
        for pv, key in zip((self.cam1,self.cam2), self.runtime.config['cameras']):
            await pv.write(int(state['devices'][key]['connected']))
        env = state.get('environment',{})
        await self.efento_state.write(encode(env))
        await self.efento_connected.write(int(bool(env.get('connected'))))
        await self.efento_alive.write(int(bool(env.get('collector_alive'))))
        await self.efento_records.write(env.get('records') or 0)
        for sensor in env.get('sensors',[]):
            group = self.efento_sensors[sensor['id']]
            for key in ('temperature','humidity','sample_time','sample_age','rssi'):
                await getattr(group,key).write(sensor[key] if sensor[key] is not None else float('nan'))
            for key in ('temperature_valid','humidity_valid'):
                await getattr(group,key).write(int(sensor[key]))
            await group.status.write(sensor['status'])
            await group.battery.write(-1 if sensor['battery_ok'] is None else int(sensor['battery_ok']))
