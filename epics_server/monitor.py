"""Real-device telemetry only. No Engine, output, trigger or camera acquisition path."""
import copy
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import shutil
import socket
import struct
import threading
import time

from app_core import ChannelConfig, CPTParser, InstanceLock, SerialNEXTransport, parse_flow, resolve_port, serial_ports
from .models import encode
from .cpt_setup import cpt_port, initialize_cpt
from .efento import EfentoBridge


DG_QUERIES = ('*IDN?', 'TSRC?', 'BURM?', 'BURC?', 'BURP?', 'DLAY? 2', 'DLAY? 3')
CPT_INITIALIZATION_COOLDOWN = 30.0
CPT_STREAM_TIMEOUT = 3.0


def dg_query(sock, reader, query):
    if query not in DG_QUERIES:
        raise PermissionError('Read-only DG query allowlist')
    sock.sendall((query+'\n').encode('ascii'))
    raw = reader.readline(512)
    if not raw.endswith(b'\n'):
        raise OSError('Incomplete DG reply')
    return raw.decode('ascii').strip()


class ReadOnlyNEX(SerialNEXTransport):
    def exchange(self, command, cancel):
        if command != f'RF{self.cfg.mfc_channel}':
            raise PermissionError('Read-only MFC: RF query only')
        return super().exchange(command, cancel)


def discover_cameras(local_ip, audit):
    found = {}
    rid = 1
    packet = struct.pack('!BBHHH', 0x42, 0x11, 2, 0, rid)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((local_ip, 0))
        sock.settimeout(.2)
        audit('GVCP', 'TX_DISCOVERY', packet.hex())
        sock.sendto(packet, ('169.254.255.255', 3956))
        deadline = time.monotonic()+1.5
        while time.monotonic() < deadline:
            try: data, address = sock.recvfrom(4096)
            except socket.timeout: continue
            if len(data) < 256: continue
            status, ack, length, ackid = struct.unpack('!4H', data[:8])
            if status or ack != 3 or ackid != rid or len(data) < 8+length: continue
            p = data[8:]
            field = lambda start, count: p[start:start+count].split(b'\0')[0].decode('ascii', 'replace')
            key = 'DEV_'+p[10:16].hex().upper()
            found[key] = dict(id=key, ip=address[0], model=field(104,32), serial=field(216,16),
                              firmware=field(136,32), connected=True, time=time.time(),
                              status='DISCOVERED', acquisition_tested=False)
            audit(key, 'RX_DISCOVERY', found[key])
    return found


class MonitorRuntime:
    def __init__(self, root, config_path, *, start_workers=True, acquire_device_lock=True):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.config = json.loads(Path(config_path).read_text(encoding='utf-8-sig'))
        self.efento = EfentoBridge(self.config['efento']) if self.config.get('efento') else None
        self.instance = InstanceLock(self.root/'monitor.lock')
        try:self.device_lock = InstanceLock(Path(config_path).resolve().parent/'devices.lock') if acquire_device_lock else None
        except Exception:
            self.instance.close()
            raise
        self.lock = threading.RLock()
        self.closed = threading.Event()
        self.workers = []
        self.logger = logging.getLogger('mothership.monitor.'+str(id(self)))
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.handler = RotatingFileHandler(self.root/'read_only_wire.jsonl', maxBytes=2_000_000, backupCount=3, encoding='utf-8')
        self.logger.addHandler(self.handler)
        self.devices = {}
        for ch in self.config['channels']:
            for kind, serial in (('mfc',ch['nex_serial']), ('cpt',ch['cpt_serial'])):
                self.devices[f'{kind}{ch["index"]}'] = dict(status='WAITING', connected=False, serial=serial, value=None, time=None)
        self.devices['dg645'] = dict(status='WAITING', connected=False, time=None)
        for key in self.config['cameras']:
            self.devices[key] = dict(status='WAITING', connected=False, time=None, acquisition_tested=False)
        if start_workers:
            for ch in self.config['channels']:
                self._start(self._mfc, ch)
                self._start(self._cpt, ch)
            self._start(self._dg)
            self._start(self._cameras)
            if self.efento: self._start(self.efento.run, self.closed)

    def _start(self, target, *args):
        worker = threading.Thread(target=target, args=args, daemon=True)
        self.workers.append(worker)
        worker.start()

    def audit(self, device, direction, data):
        self.logger.info(encode(dict(time=time.time(), device=device, direction=direction, data=data)))

    def wire(self, port, direction, data, baud=None):
        self.audit(port, direction, dict(hex=bytes(data).hex(), ascii=bytes(data).decode('ascii','replace'), baud=baud))

    def event(self, level, port, message, fields):
        self.audit(port, level, dict(message=message, **fields))

    def _update(self, key, **fields):
        with self.lock:
            if fields.get('connected') is True and 'error' not in fields:
                self.devices[key].pop('error', None)
            self.devices[key].update(fields)

    def _mfc(self, ch):
        key = f'mfc{ch["index"]}'
        cfg = ChannelConfig(index=ch['index'], mfc_channel=ch['mfc_channel'], nex_serial=ch['nex_serial'])
        while not self.closed.is_set():
            transport = None
            try:
                port = resolve_port('', ch['nex_serial'], '', serial_ports())
                transport = ReadOnlyNEX(cfg, self, port)
                while not self.closed.is_set():
                    reply = transport.exchange(f'RF{cfg.mfc_channel}', self.closed)
                    value = parse_flow(reply, cfg.mfc_channel, cfg)
                    self._update(key, status='QUERY_OK', connected=True, port=port, value=value, raw=reply, time=time.time())
                    if self.closed.wait(1): break
            except Exception as exc:
                self._update(key, status='UNAVAILABLE', connected=False, value=None, error=str(exc)[:200])
            finally:
                if transport: transport.close()  # Close handle only; never sends SS/SF.
            self.closed.wait(3)

    def _cpt(self, ch):
        import serial
        key = f'cpt{ch["index"]}'
        cfg = ChannelConfig(index=ch['index'], cpt_zero_status_is_measurement=ch.get('cpt_zero_status_is_measurement',False))
        allowed = ch.get('cpt_initialize',False) is True
        next_initialization = 0.0
        initialization_attempts = 0
        connection_count = 0
        self._update(key, initialization_allowed=allowed, zero_status_is_measurement=cfg.cpt_zero_status_is_measurement,
                     calibration='legacy_conversion_unverified_checksum', sample_count=0, init_tx_count=0)
        def wire(direction, data, baud, index=None):
            self.audit(key, direction, dict(hex=bytes(data).hex(), baud=baud, index=index, serial=ch['cpt_serial']))
        while not self.closed.is_set():
            try:
                port = cpt_port(ch['cpt_serial'], serial_ports())
                parser = CPTParser(cfg)
                with serial.Serial(port=None, baudrate=230400, timeout=.025, write_timeout=.5) as ser:
                    ser.dtr = allowed  # Same DTR/RTS levels as the established CPTReader.
                    ser.rts = False
                    ser.port = port
                    ser.open()
                    connection_count += 1
                    attempted = False  # One setup per connection, with a cross-connection cooldown.
                    self._update(key, status='PROBING' if allowed else 'PASSIVE_LISTEN', connected=True,
                                 port=port, value=None, time=None, sample_count=0, rx_bytes=0,
                                 last_rx=None, raw=None, quality=None, connection_count=connection_count)
                    self.audit(key, 'CPT_CONNECTED', dict(port=port, connection_count=connection_count))
                    rx_bytes = 0
                    sample_count = 0
                    probe_until = time.monotonic()+1.2
                    verify_until = None
                    last_wire = 0.
                    last_sample = None
                    retry_reported = False
                    while not self.closed.is_set():
                        now = time.monotonic()
                        if allowed and not attempted and sample_count == 0 and now >= probe_until:
                            if now >= next_initialization:
                                attempted = True
                                initialization_attempts += 1
                                self._update(key, status='INITIALIZING', value=None, time=None,
                                             initialization_attempts=initialization_attempts, init_tx_count=0)
                                self.audit(key, 'CPT_INIT_START', dict(attempt=initialization_attempts))
                                try:
                                    count = initialize_cpt(ser,self.closed,wire)
                                finally:
                                    next_initialization = time.monotonic()+CPT_INITIALIZATION_COOLDOWN
                                self._update(key, init_tx_count=count, status='WAITING_FOR_DATA')
                                self.audit(key, 'CPT_INIT_DONE', dict(attempt=initialization_attempts, count=count))
                                parser = CPTParser(cfg)
                                verify_until = time.monotonic()+4
                            elif not retry_reported:
                                self._update(key, status='RETRY_WAIT', value=None, time=None)
                                retry_reported = True
                        data = ser.read(min(4096, max(1, ser.in_waiting)))
                        if verify_until and sample_count == 0 and time.monotonic() > verify_until:
                            raise TimeoutError('No valid CPT samples after initialization; retry is rate limited')
                        if last_sample is not None and time.monotonic()-last_sample > CPT_STREAM_TIMEOUT:
                            raise TimeoutError('CPT pressure stream stopped; reconnecting')
                        if not data: continue
                        rx_bytes += len(data)
                        samples = parser.feed(data)
                        # Keep representative raw RX evidence without flooding the command audit.
                        if time.monotonic()-last_wire >= 1:
                            wire('RX_CPT_SAMPLE',data,230400)
                            last_wire = time.monotonic()
                        fields = dict(rx_bytes=rx_bytes, last_rx=time.time(), status_frames=parser.status_frames,
                                      bad_bytes=parser.bad_bytes)
                        if samples:
                            last_sample = time.monotonic()
                            verify_until = None
                            sample_count += len(samples)
                            last = samples[-1]
                            fields.update(status='RECEIVING', connected=True, value=last.value, time=last.wall,
                                          raw=last.raw, sample_count=sample_count,
                                          quality='legacy_zero_status' if last.raw.startswith('7900') else last.quality)
                        elif sample_count == 0: fields.update(status='UNVERIFIED_DATA')
                        self._update(key, **fields)
            except Exception as exc:
                if self.closed.is_set(): break
                self._update(key, status='CPT_UNAVAILABLE', connected=False, value=None, time=None, error=str(exc)[:200])
                self.audit(key, 'CPT_DISCONNECTED', dict(error=str(exc)[:200]))
            self.closed.wait(3)

    def _dg(self):
        host = self.config['dg645']['host']
        while not self.closed.is_set():
            try:
                with socket.create_connection((host,5025), timeout=1.5, source_address=(self.config['local_ip'],0)) as sock:
                    with sock.makefile('rb') as reader:
                        replies = {}
                        for query in DG_QUERIES:
                            if self.closed.is_set(): break
                            self.audit('DG645', 'TX_QUERY', query)
                            replies[query] = dg_query(sock,reader,query)
                            self.audit('DG645', 'RX', replies[query])
                            if query == '*IDN?' and 'DG645' not in replies[query]:
                                raise ValueError('Unexpected instrument identity')
                    self._update('dg645', status='QUERY_OK', connected=True, ip=host, time=time.time(), readback=replies)
            except Exception as exc:
                self._update('dg645', status='UNAVAILABLE', connected=False, error=str(exc)[:200])
            self.closed.wait(10)

    def _cameras(self):
        while not self.closed.is_set():
            try:
                found = discover_cameras(self.config['local_ip'], self.audit)
                for key in self.config['cameras']:
                    if key in found: self._update(key, **found[key])
                    else: self._update(key, connected=False, status='NOT_DISCOVERED')
            except Exception as exc:
                for key in self.config['cameras']:
                    self._update(key, connected=False, status='UNAVAILABLE', error=str(exc)[:200])
            self.closed.wait(10)

    def snapshot(self):
        now = time.time()
        with self.lock: devices = copy.deepcopy(self.devices)
        channels = {}
        for ch in self.config['channels']:
            idx = str(ch['index'])
            cpt, mfc = devices['cpt'+idx], devices['mfc'+idx]
            age = now-cpt['time'] if cpt['time'] is not None else None
            flow_age = now-mfc['time'] if mfc['time'] is not None else None
            valid = cpt['connected'] and age is not None and age <= 1
            flow_valid = mfc['connected'] and flow_age is not None and flow_age <= 3
            channels[idx] = dict(state='READ_ONLY', pressure=cpt['value'] if valid else None,
                pressure_age=age, flow_actual=mfc['value'] if flow_valid else None, flow_age=flow_age,
                flow_valid=flow_valid, flow_requested=None, flow_acknowledged=None, stop_confirmed=False,
                message=f'MFC {mfc["status"]} / CPT {cpt["status"]}', map_points=[])
        return dict(simulated=False, read_only=True, hardware_enabled=False, mode='hardware_monitor',
            time=now, prefix='MS:P01:', owner=None, lease_remaining=0, channels=channels, devices=devices,
            environment=self.efento.snapshot(now) if self.efento else dict(enabled=False,sensors=[]),
            run=None, fault='', events=[], analysis_busy=False, disk_free=shutil.disk_usage(self.root).free)

    def close(self):
        self.closed.set()
        for worker in self.workers: worker.join(15)
        if any(worker.is_alive() for worker in self.workers):
            raise RuntimeError('Monitor workers still own devices; ownership lock retained')
        self.handler.close()
        self.logger.removeHandler(self.handler)
        self.instance.close()
        if self.device_lock:self.device_lock.close()
