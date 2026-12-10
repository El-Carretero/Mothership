"""CPT-only setup, using the existing Mothership byte trace and timing."""
import time
from concurrent.futures import CancelledError
from app_core import INIT_TRACE, resolve_port


def cpt_port(serial_id, inventory):
    port = resolve_port('', serial_id, '', inventory)
    matches = [entry for entry in inventory if entry['port'] == port]
    if len(matches) != 1 or (matches[0]['vid'], matches[0]['pid']) != (0x10c4, 0xea60):
        raise PermissionError('CPT initialization requires the registered CP2102 identity')
    return port


def initialize_cpt(ser, stop, audit, *, clock=time.monotonic):
    """One bounded replay. Never accepts an arbitrary command or flow-device port."""
    if not INIT_TRACE: raise ValueError('Missing CPT initialization trace')
    ser.baudrate = 4800
    try:
        if ser.in_waiting:
            audit('SETUP_PENDING_RX', ser.read(ser.in_waiting), 4800, None)
        base = clock()
        for index, (offset, text) in enumerate(INIT_TRACE):
            if stop.wait(max(0, base+offset-clock())): raise CancelledError()
            command = bytes.fromhex(text)
            audit('TX_CPT_INIT', command, 4800, index)
            if ser.write(command) != len(command): raise OSError('Incomplete CPT initialization write')
            until = clock()+.04
            while not stop.is_set() and clock() < until:
                data = ser.read(max(1, min(ser.in_waiting, 4096)))
                if data: audit('SETUP_RX_UNVERIFIED', data, 4800, index)
        if stop.wait(1): raise CancelledError()
        return len(INIT_TRACE)
    finally:
        ser.baudrate = 230400
