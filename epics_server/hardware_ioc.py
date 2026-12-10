"""Authenticated control IOC retaining the existing environmental telemetry PVs."""
import asyncio
from caproto.server import pvproperty,SubGroup
from .ioc import MothershipIOC
from .monitor_ioc import MonitorChannelPVs,EfentoSensorPVs
from .models import encode

class HardwareIOC(MothershipIOC):
    read_only=pvproperty(name='SYS:READ_ONLY',value=0,read_only=True)
    dg_connected=pvproperty(name='DG:CONNECTED',value=0,read_only=True)
    dg_idn=pvproperty(name='DG:IDN',value='',max_length=120,read_only=True)
    cam1=pvproperty(name='CAM1:DISCOVERED',value=0,read_only=True)
    cam2=pvproperty(name='CAM2:DISCOVERED',value=0,read_only=True)
    efento_state=pvproperty(name='EFENTO:SNAPSHOT',value='{}',max_length=16384,read_only=True)
    efento_connected=pvproperty(name='EFENTO:CONNECTED',value=0,read_only=True)
    efento_alive=pvproperty(name='EFENTO:COLLECTOR_ALIVE',value=0,read_only=True)
    efento_records=pvproperty(name='EFENTO:RECORDS',value=0.,read_only=True)
    ch1=SubGroup(MonitorChannelPVs,prefix='CH1:')
    ch2=SubGroup(MonitorChannelPVs,prefix='CH2:')

    def __init__(self,runtime,**kwargs):
        super().__init__(runtime,**kwargs)
        self.efento_sensors={}
        for sensor in runtime.efento.sensors if runtime.efento else []:
            group=EfentoSensorPVs(prefix=self.prefix+'EFENTO:'+sensor['id']+':')
            self.efento_sensors[sensor['id']]=group;self.pvdb.update(group.pvdb)

    @efento_state.scan(period=.5)
    async def efento_state(self,instance,async_lib):
        state=await asyncio.to_thread(self.runtime.snapshot)
        env=state.get('environment',{});devices=state.get('devices',{})
        await instance.write(encode(env))
        for pv,key in ((self.efento_connected,'connected'),(self.efento_alive,'collector_alive')):
            await pv.write(int(bool(env.get(key))))
        await self.efento_records.write(env.get('records') or 0)
        for sensor in env.get('sensors',[]):
            group=self.efento_sensors[sensor['id']]
            for key in ('temperature','humidity','sample_time','sample_age','rssi'):
                await getattr(group,key).write(sensor[key] if sensor[key] is not None else float('nan'))
            for key in ('temperature_valid','humidity_valid'):await getattr(group,key).write(int(sensor[key]))
            await group.status.write(sensor['status'])
            await group.battery.write(-1 if sensor['battery_ok'] is None else int(sensor['battery_ok']))
        dg=devices.get('dg645',{})
        await self.dg_connected.write(int(bool(dg.get('connected'))))
        await self.dg_idn.write(dg.get('readback',{}).get('*IDN?',''))
        for pv,key in zip((self.cam1,self.cam2),self.runtime.profile.monitor['cameras']):
            await pv.write(int(bool(devices.get(key,{}).get('connected'))))
        for i,pv in ((1,self.ch1.flow_valid),(2,self.ch2.flow_valid)):
            ch=state['channels'].get(str(i),{})
            await pv.write(int(ch.get('flow_actual') is not None and ch.get('flow_age') is not None and ch['flow_age']<=1.5))
