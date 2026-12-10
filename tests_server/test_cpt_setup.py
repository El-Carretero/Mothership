from types import SimpleNamespace
import pytest
from app_core import INIT_TRACE, CPTParser, ChannelConfig
from epics_server.cpt_setup import cpt_port, initialize_cpt


def test_cpt_setup_rejects_wrong_usb_hardware_even_with_matching_serial():
    with pytest.raises(PermissionError):
        cpt_port('target',[dict(port='COM4',serial='target',vid=0x403,pid=0x6001)])
    assert cpt_port('target',[dict(port='COM7',serial='target',vid=0x10c4,pid=0xea60)])=='COM7'


def test_cpt_setup_uses_exact_legacy_trace_and_returns_to_measurement_baud():
    clock=SimpleNamespace(now=0)
    def wait(duration): clock.now+=duration; return False
    sent=[]
    class Serial:
        baudrate=230400
        in_waiting=0
        def write(self,data): sent.append((clock.now,self.baudrate,data)); return len(data)
        def read(self,count): clock.now+=.05; return b''
    ser=Serial()
    count=initialize_cpt(ser,SimpleNamespace(wait=wait,is_set=lambda:False),lambda *args:None,clock=lambda:clock.now)
    assert count==len(INIT_TRACE)==38
    assert ser.baudrate==230400
    assert [(baud,data) for _,baud,data in sent]==[(4800,bytes.fromhex(hexcmd)) for _,hexcmd in INIT_TRACE]
    assert all(when>=offset for (when,_,_),(offset,_) in zip(sent,INIT_TRACE))


def test_failed_cpt_write_stops_setup_and_restores_baud():
    sent=[]
    ser=SimpleNamespace(baudrate=230400,in_waiting=0,write=lambda data:sent.append(data) or 0)
    with pytest.raises(OSError):
        initialize_cpt(ser,SimpleNamespace(wait=lambda _:False),lambda *args:None)
    assert len(sent)==1 and ser.baudrate==230400


def test_legacy_zero_profile_is_explicit_and_does_not_change_strict_default():
    raw=bytes.fromhex('790000000000')*5
    assert CPTParser(ChannelConfig()).feed(raw)==[]
    samples=CPTParser(ChannelConfig(cpt_zero_status_is_measurement=True)).feed(raw)
    assert len(samples)==5 and all(s.value==0 for s in samples)
