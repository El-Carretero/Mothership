#!/usr/bin/env python3
"""MFCPT 2.1 — CPT acquisition, NEX1200 pressure/flow control and recording.

The filename is retained for compatibility with existing shortcuts.
Real hardware protocols require commissioning; no undocumented pump/gauge
commands are invented. Core, simulation and tests use only the standard library.
GUI requires matplotlib; real serial connections additionally require pyserial.
"""
from __future__ import annotations

import argparse
import csv
import dataclasses
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, timezone
from concurrent.futures import Future, CancelledError, ThreadPoolExecutor
from collections import deque
from contextlib import contextmanager
from functools import wraps
import hashlib
import heapq
import itertools
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import queue
import random
import re
import shutil
import sqlite3
import statistics
import sys
import threading
import time
import traceback
import uuid
import zipfile

VERSION = "2.1.1"
APP_NAME = "MFCPT"
PLOT_LOCK = threading.RLock()
NEX_PROTOCOL_SOURCE = {
    "manual": "NEX1200M Instruction Manual, 08/2012, RS232 Rev2.5_070906, pp.45-49",
    "product_url": "https://www.nextroninc.com/products/1842",
    "rules": "RF: numeric ASCII; SS/SF: OK; invalid command: INVALID; invalid parameter: ?!; CR terminator",
}
FRAME_LEN = 6
MARKER = bytes.fromhex("78 F6 39 DF F2 56")
PREFIXES = (b"\x7a\xff", b"\x79\x00")
NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
INIT_TRACE = [
    (0.000000, '00 F2 2F 0F 00 3C'),
    (0.736952, 'FE C0 73'),
    (0.918947, 'FE F2 ED 01 00 EA'),
    (1.104952, 'FE 30 AD'),
    (1.279950, 'FE F2 ED 37 00 6D'),
    (1.472966, 'FE F2 ED 36 00 78'),
    (1.673958, 'FE F2 ED 35 00 47'),
    (1.861952, 'FE F2 ED 38 00 AE'),
    (2.047966, 'FE F2 ED 4F 00 67'),
    (2.240945, 'FE F2 ED 4E 00 72'),
    (2.437966, 'FE F2 ED 4D 00 4D'),
    (2.625976, 'FE F2 ED 4B 00 33'),
    (2.813945, 'FE F2 ED 27 00 3A'),
    (3.012049, 'FE F2 ED 29 00 EC'),
    (3.201947, 'FE F2 ED 6F 00 C9'),
    (3.378944, 'FE C0 73'),
    (3.558966, 'FE F4 FF DF 00 86 FF 20 C8'),
    (3.741947, 'FE F2 ED 23 00 6E'),
    (3.923948, 'FE F2 ED 07 65 A8'),
    (4.109947, 'FE F2 ED 07 68 8B'),
    (4.290952, 'FE F2 ED 07 69 8C'),
    (4.470944, 'FE F2 ED 07 6A 85'),
    (4.651956, 'FE F2 ED 07 6B 82'),
    (4.833944, 'FE F2 ED 07 6C 97'),
    (5.009947, 'FE F2 ED 07 66 A1'),
    (5.186942, 'FE F2 ED 07 67 A6'),
    (5.365942, 'FE F2 ED 07 5A 15'),
    (5.552940, 'FE 00 3D'),
    (6.244942, 'FE 00 3D'),
    (6.995945, 'FE 00 3D'),
    (7.746942, 'FE 00 3D'),
    (9.376944, 'FE C0 73'),
    (10.208958, 'FE F6 F1 15 01 EE C9 C3 E8 42 48 71'),
    (10.565944, 'FE 00 3D'),
    (10.752942, 'FE F4 FF 07 65 A8 FF 0A 1E'),
    (10.948952, 'FE F4 FF 07 66 A1 FF 00 28'),
    (11.142936, 'FE F4 FF 07 67 A6 FF 00 28'),
    (11.338958, 'FE F4 FF 07 64 AF FF 01 2F'),
]


class ControlError(Exception): pass
class ProtocolError(ControlError): pass
class CommunicationError(ControlError): pass
class ValidationError(ControlError): pass


def number(value, low=None, high=None, name="value"):
    text = str(value).strip()
    if not re.fullmatch(NUMBER, text):
        raise ValidationError(f"{name}: enter one complete number")
    result = float(text)
    if not math.isfinite(result):
        raise ValidationError(f"{name}: finite number required")
    if low is not None and result < low or high is not None and result > high:
        raise ValidationError(f"{name}: allowed range {low} to {high}")
    return result


def clamp(x, lo, hi): return min(hi, max(lo, x))


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def user_data_dir():
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local")))
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share")))
    return root / APP_NAME


class InstanceLock:
    """OS lock is released on exit/crash; stale PID text is never trusted."""
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        self.file.seek(0)
        if self.file.read(1) == b"":
            self.file.write(b" "); self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            raise ControlError("MFCPT is already running. Open the existing window.")

    def close(self):
        if not self.file.closed:
            if os.name == "nt":
                import msvcrt
                self.file.seek(0); msvcrt.locking(self.file.fileno(), msvcrt.LK_UNLCK, 1)
            self.file.close()


@dataclass
class ChannelConfig:
    index: int = 1
    enabled: bool = True
    name: str = "CH1"
    cpt_port: str = "COM5"
    nex_port: str = "COM7"
    cpt_serial: str = ""
    nex_serial: str = ""
    cpt_location: str = ""
    nex_location: str = ""
    mfc_channel: int = 1
    nex_baud: int = 9600
    terminator: str = "CR"
    serial_timeout: float = 0.4
    poll_interval: float = 0.2
    ack_pattern: str = r"^OK$"  # Nextron NEX1200 manual p.49; no invented ACK/echo success.
    flow_pattern: str = ""  # Optional FULL regex with a named 'value' capture.
    cpt_a: float = 0.1
    cpt_b: float = 0.0
    cpt_zero_status_is_measurement: bool = False
    pressure_reference: float = 1000.0
    pressure_min: float = 0.0
    pressure_max: float = 1000.0
    pressure_label: str = "Pressure (legacy conversion)"
    flow_unit: str = "device unit"
    flow_max: float = 1000.0
    flow_tolerance: float = 25.0
    zero_tolerance: float = 2.0
    flow_response_timeout: float = 5.0
    stale_seconds: float = 1.0
    high_pressure_limit: float = 950.0
    slew_per_second: float = 100.0
    setup_tag: str = "Default setup - verify gas and pump configuration"
    kp: float = 0.35
    ki: float = 0.06
    filter_tau: float = 0.8
    deadband: float = 0.25
    trim_limit: float = 50.0
    lock_error: float = 0.35
    release_error: float = 0.8
    scan_min_flow: float = 0.0
    scan_step: float = 20.0
    scan_max_flow: float = 1000.0
    scan_max_pressure: float = 900.0
    scan_dwell: float = 8.0
    scan_timeout: float = 45.0
    scan_window: float = 4.0
    scan_hold: float = 3.0
    scan_std: float = 1.0
    scan_slope: float = 0.5
    scan_mean_delta: float = 0.5

    def validate(self):
        if self.index not in (1, 2, 3): raise ValidationError("Channel index must be 1..3")
        if int(self.mfc_channel) != self.mfc_channel or not 1 <= self.mfc_channel <= 8:
            raise ValidationError("MFC channel must be an integer 1..8")
        if self.terminator not in ("CR", "CRLF"): raise ValidationError("Terminator must be CR or CRLF")
        if not isinstance(self.cpt_zero_status_is_measurement, bool):
            raise ValidationError("CPT zero-status interpretation must be explicitly true or false")
        if self.nex_baud not in (1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200):
            raise ValidationError("Unsupported configured NEX baud")
        for item in dataclasses.fields(self):
            if item.type == "float" or item.type is float:
                v = getattr(self, item.name)
                if not isinstance(v, (float, int)) or not math.isfinite(v):
                    raise ValidationError(f"{item.name}: finite number required")
        for key in ("flow_max", "stale_seconds", "serial_timeout", "slew_per_second", "scan_step", "scan_dwell", "scan_window", "scan_hold", "flow_response_timeout", "filter_tau"):
            if getattr(self, key) <= 0: raise ValidationError(f"{key}: must be positive")
        if not 0.1 <= self.serial_timeout <= 2: raise ValidationError("Serial timeout must be 0.1..2 s")
        if not .1 <= self.poll_interval <= 5: raise ValidationError("Flow polling interval must be 0.1..5 s")
        if not .2 <= self.stale_seconds <= 10: raise ValidationError("Pressure timeout must be 0.2..10 s")
        for key in ("kp", "ki", "deadband", "trim_limit", "flow_tolerance", "zero_tolerance", "scan_std", "scan_slope", "scan_mean_delta"):
            if getattr(self, key) < 0: raise ValidationError(f"{key}: cannot be negative")
        if not self.pressure_min < self.high_pressure_limit <= self.pressure_max:
            raise ValidationError("Pressure trip limit must be inside the calibrated range")
        if not self.pressure_min < self.scan_max_pressure <= self.high_pressure_limit:
            raise ValidationError("Scan pressure limit must not exceed pressure trip limit")
        if not 0 < self.scan_max_flow <= self.flow_max:
            raise ValidationError("Scan flow limit must be within MFC range")
        if not 0 <= self.scan_min_flow < self.scan_max_flow:
            raise ValidationError("Require 0 <= scan minimum flow < scan maximum flow")
        if self.scan_timeout < self.scan_dwell + self.scan_hold:
            raise ValidationError("Scan timeout must cover dwell and stable hold")
        if not 0 <= self.deadband <= self.lock_error < self.release_error:
            raise ValidationError("Require deadband <= lock error < release error")
        if not self.cpt_a > 0: raise ValidationError("CPT scale must be positive")
        try:
            re.compile(self.ack_pattern)
            if self.flow_pattern:
                compiled = re.compile(self.flow_pattern)
                if "value" not in compiled.groupindex:
                    raise ValidationError("Flow regex needs a named (?P<value>...) field")
        except re.error as e:
            raise ValidationError(f"Invalid response pattern: {e}")
        if not self.ack_pattern.strip(): raise ValidationError("ACK pattern must not be empty")
        return self

    def signature(self, demo=False, *, legacy=False):
        fields = {k: getattr(self, k) for k in (
            "mfc_channel", "cpt_a", "cpt_b", "cpt_zero_status_is_measurement", "pressure_reference", "pressure_min", "pressure_max",
            "pressure_label", "flow_unit", "flow_max", "setup_tag")}
        fields.update(cpt_identity=self.cpt_serial or self.cpt_port.upper(),
                      nex_identity=self.nex_serial or self.nex_port.upper(), demo=demo)
        if not legacy:
            for key in ("cpt_a", "cpt_b", "pressure_reference", "pressure_min", "pressure_max", "flow_max"):
                fields[key] = float(fields[key]) or 0.0
            fields["mfc_channel"] = int(fields["mfc_channel"])
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def load_configs(path):
    path = Path(path)
    if not path.exists():
        return [ChannelConfig(index=i, name=f"CH{i}", enabled=(i == 1),
                              cpt_port="COM5" if i == 1 else "", nex_port="COM7",
                              mfc_channel=i) for i in (1, 2, 3)]
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != 2: raise ValidationError("Unsupported settings schema; settings were not overwritten")
    configs = [ChannelConfig(**x).validate() for x in data["channels"]]
    if [c.index for c in configs] != [1, 2, 3]: raise ValidationError("Settings must contain CH1, CH2, CH3")
    return configs


def save_configs(path, configs):
    for c in configs: c.validate()
    atomic_json(path, {"schema": 2, "version": VERSION, "channels": [asdict(c) for c in configs]})


@dataclass(frozen=True)
class PressureSample:
    seq: int
    wall: float
    mono: float
    value: float
    raw: str = ""
    quality: str = "legacy_unverified_checksum"


class LatestPressure:
    def __init__(self):
        self.lock = threading.Lock(); self.value = None; self.status = "Disconnected"
    def publish(self, sample):
        with self.lock: self.value = sample
    def read(self):
        with self.lock: return self.value
    def set_status(self, status):
        with self.lock: self.status = status
    def get_status(self):
        with self.lock: return self.status


class CPTParser:
    """Legacy framing/scale, explicit range checks and bytewise resynchronization.

    No checksum algorithm was supplied. It is not claimed to be verified.
    Each read batch has a host reception timestamp, not a device sample clock.
    """
    def __init__(self, cfg, required_run=5):
        self.cfg = cfg; self.buffer = bytearray(); self.seq = 0
        self.required_run = required_run; self.good_run = 0; self.confirmed = False
        self.candidates = []; self.bad_bytes = 0; self.status_frames = 0

    def feed(self, data, wall=None, mono=None):
        self.buffer.extend(data)
        wall = time.time() if wall is None else wall
        mono = time.monotonic() if mono is None else mono
        result = []
        while len(self.buffer) >= FRAME_LEN:
            frame = bytes(self.buffer[:6])
            if frame == MARKER:
                del self.buffer[:6]; continue
            if frame[:2] == PREFIXES[1] and not self.cfg.cpt_zero_status_is_measurement:
                # This legacy prefix has no documented measurement semantics.
                # Keep it in the wire record, but never renew pressure freshness
                # by converting an unverified status into a normal zero value.
                del self.buffer[:6]; self.status_frames += 1
                self.good_run = 0; self.confirmed = False; self.candidates.clear()
                continue
            valid = frame[:2] in PREFIXES
            value = None
            if valid:
                count = (frame[3] << 8) | (0xff - frame[4])
                value = 0.0 if frame[:2] == PREFIXES[1] else self.cfg.pressure_reference - (self.cfg.cpt_a * count + self.cfg.cpt_b)
                valid = math.isfinite(value) and self.cfg.pressure_min <= value <= self.cfg.pressure_max
            if not valid:
                del self.buffer[0]
                self.bad_bytes += 1; self.good_run = 0; self.confirmed = False; self.candidates.clear()
                continue
            del self.buffer[:6]
            self.seq += 1; self.good_run += 1
            sample = PressureSample(self.seq, wall, mono, value, frame.hex().upper())
            if self.confirmed:
                result.append(sample)
            else:
                self.candidates.append(sample)
                if self.good_run >= self.required_run:
                    self.confirmed = True; result.extend(self.candidates); self.candidates.clear()
        return result


def parse_flow(reply, channel, cfg):
    text = reply.strip()
    if cfg.flow_pattern:
        match = re.fullmatch(cfg.flow_pattern, text)
        if not match: raise ProtocolError(f"Unrecognized flow response: {text!r}")
        value = number(match.group("value"))
    elif re.fullmatch(NUMBER, text):
        value = number(text)
    else:
        # An explicitly tagged response is accepted only for the requested channel.
        match = re.fullmatch(r"#?RF(\d+)\s*(?:[:=,]\s*|\s+)(" + NUMBER + r")", text, re.I)
        if not match or int(match.group(1)) != channel:
            raise ProtocolError(f"Unrecognized/wrong-channel flow response: {text!r}")
        value = number(match.group(2))
    if not -cfg.flow_tolerance <= value <= cfg.flow_max + cfg.flow_tolerance:
        raise ProtocolError(f"Flow outside configured range: {value}")
    return value


@dataclass(frozen=True)
class Receipt:
    command: str
    reply: str
    acknowledged: bool
    wall: float
    mono: float


@dataclass(frozen=True)
class FlowReading:
    value: float
    wall: float
    mono: float


class SessionStore:
    """One SQLite writer. Producers never wait for disk or silently drop samples."""
    def __init__(self, root, configs, demo=False, max_queue=50000):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S") + "_" + uuid.uuid4().hex[:8]
        self.directory = Path(root) / "sessions" / stamp
        self.directory.mkdir(parents=True)
        self.db_path = self.directory / "session.sqlite"
        self.session_id = stamp
        self.queue = queue.Queue(maxsize=max_queue)
        self.accept_lock = threading.Lock()
        self.failed = threading.Event(); self.ready = threading.Event(); self.closed = threading.Event()
        self.stop_event = threading.Event(); self.error = ""; self.dropped = 0
        self.metadata = {"schema": 2, "version": VERSION, "session_id": stamp, "demo": demo,
                         "started_utc": datetime.now(timezone.utc).isoformat(),
                         "timestamp_basis": "host reception time; not a device sample clock",
                         "nex_protocol_source": NEX_PROTOCOL_SOURCE,
                         "channels": [asdict(c) for c in configs]}
        atomic_json(self.directory / "session.json", self.metadata)
        self.log = logging.getLogger("MFCPT." + stamp); self.log.setLevel(logging.INFO); self.log.propagate = False
        handler = RotatingFileHandler(self.directory / "diagnostic.log", maxBytes=8_000_000, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.log.addHandler(handler)
        self.wire_log = logging.getLogger("MFCPT.wire." + stamp); self.wire_log.setLevel(logging.INFO); self.wire_log.propagate = False
        wire = RotatingFileHandler(self.directory / "serial.jsonl", maxBytes=8_000_000, backupCount=5, encoding="utf-8")
        self.wire_log.addHandler(wire)
        self.thread = threading.Thread(target=self._run, name="SQLite writer", daemon=False)
        self.thread.start()
        if not self.ready.wait(5) or self.failed.is_set():
            # A slow connect can finish after the constructor has timed out.
            # Request cancellation so that it cannot leave an orphan writer.
            with self.accept_lock: self.stop_event.set()
            self.thread.join(2)
            raise ControlError("Cannot create session database: " + (self.error or "initialization timed out"))

    def put(self, kind, values):
        with self.accept_lock:
            if self.stop_event.is_set() or self.closed.is_set() or self.failed.is_set(): return False
            try:
                self.queue.put_nowait((kind, values)); return True
            except queue.Full:
                self.dropped += 1; self.error = "Recording queue full; acquisition cannot be recorded"
                self.failed.set(); return False

    def pressure(self, ch, p):
        return self.put("pressure", (ch, p.wall, p.mono, p.seq, p.value, p.raw, p.quality))

    def event(self, level, source, message, details=None):
        payload = (time.time(), level, source, message, json.dumps(details or {}, ensure_ascii=False, default=str))
        self.put("event", payload)

    def wire(self, source, direction, data, baud=0):
        self.put("wire", {"wall": time.time(), "mono": time.monotonic(), "source": source,
                          "direction": direction, "baud": baud, "hex": bytes(data).hex().upper()})

    def telemetry(self, values): return self.put("telemetry", values)

    def _run(self):
        conn = None
        try:
            conn = sqlite3.connect(self.db_path, timeout=2)
            conn.execute("PRAGMA journal_mode=WAL"); conn.execute("PRAGMA synchronous=FULL")
            conn.executescript('''
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE pressure(id INTEGER PRIMARY KEY, channel INTEGER, wall REAL, mono REAL,
                    seq INTEGER, value REAL, raw_hex TEXT, quality TEXT);
                CREATE INDEX pressure_time ON pressure(channel,wall);
                CREATE TABLE telemetry(id INTEGER PRIMARY KEY, channel INTEGER, wall REAL, mono REAL,
                    pressure REAL, target REAL, flow_actual REAL, flow_requested REAL, flow_commanded REAL,
                    flow_acknowledged REAL, state TEXT, mode TEXT, pressure_age REAL, flow_age REAL,
                    filtered_pressure REAL, trim REAL, auto_state TEXT);
                CREATE INDEX telemetry_time ON telemetry(channel,wall);
                CREATE TABLE events(id INTEGER PRIMARY KEY, wall REAL, level TEXT, source TEXT,
                    message TEXT, details TEXT);
                CREATE TABLE configurations(id INTEGER PRIMARY KEY, wall REAL, channel INTEGER, config_json TEXT);
            ''')
            conn.execute("INSERT INTO metadata VALUES (?,?)", ("session", json.dumps(self.metadata)))
            for cfg in self.metadata["channels"]:
                conn.execute("INSERT INTO configurations(wall,channel,config_json) VALUES (?,?,?)", (time.time(), cfg["index"], json.dumps(cfg)))
            conn.commit(); self.ready.set()
            last_commit = time.monotonic(); pending = 0
            while not self.stop_event.is_set() or not self.queue.empty():
                try: kind, values = self.queue.get(timeout=.1)
                except queue.Empty: kind = None
                if kind == "pressure":
                    conn.execute("INSERT INTO pressure(channel,wall,mono,seq,value,raw_hex,quality) VALUES (?,?,?,?,?,?,?)", values)
                elif kind == "telemetry":
                    conn.execute("INSERT INTO telemetry(channel,wall,mono,pressure,target,flow_actual,flow_requested,flow_commanded,flow_acknowledged,state,mode,pressure_age,flow_age,filtered_pressure,trim,auto_state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", values)
                elif kind == "event":
                    conn.execute("INSERT INTO events(wall,level,source,message,details) VALUES (?,?,?,?,?)", values)
                    self.log.log(getattr(logging, values[1], logging.INFO), "%s: %s %s", values[2], values[3], values[4])
                elif kind == "wire":
                    self.wire_log.info(json.dumps(values, separators=(",", ":")))
                elif kind == "configuration":
                    conn.execute("INSERT INTO configurations(wall,channel,config_json) VALUES (?,?,?)", values)
                elif kind == "map_figure":
                    try:
                        path, points, unit = values
                        with PLOT_LOCK:
                            figure = map_figure(points, unit)
                            figure.savefig(path, dpi=300, facecolor="white")
                    except Exception as e:
                        self.log.warning("Map figure export failed: %s", e)
                        conn.execute("INSERT INTO events(wall,level,source,message,details) VALUES (?,?,?,?,?)",
                                     (time.time(), "WARNING", "EXPORT", "Map figure export failed", str(e)))
                if kind is not None: pending += 1
                if pending >= 500 or time.monotonic() - last_commit >= .25:
                    conn.commit(); last_commit = time.monotonic(); pending = 0
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"; self.failed.set(); self.ready.set()
            self.log.error("Recording failure: %s", self.error)
        finally:
            if conn: conn.close()
            for logger in (self.log, self.wire_log):
                for handler in logger.handlers[:]: handler.close(); logger.removeHandler(handler)
            self.closed.set()

    def close(self, timeout=10):
        with self.accept_lock: self.stop_event.set()
        self.thread.join(timeout)
        if self.thread.is_alive(): raise ControlError("Recording writer did not finish")
        return not self.failed.is_set()


def serial_ports():
    try:
        from serial.tools import list_ports
    except ImportError:
        return []
    return [{"port": p.device, "description": p.description, "serial": p.serial_number or "",
             "location": p.location or "", "vid": p.vid, "pid": p.pid} for p in list_ports.comports()]


def resolve_port(port, serial_id, location, inventory):
    if serial_id:
        matches = [p for p in inventory if p["serial"] == serial_id]
        if len(matches) > 1 and location: matches = [p for p in matches if p["location"] == location]
        if len(matches) != 1: raise CommunicationError(f"USB identity not uniquely available: {serial_id}")
        return matches[0]["port"]
    if not port.strip(): raise ValidationError("Select a serial port first")
    return port.strip().upper()


class SerialNEXTransport:
    def __init__(self, cfg, store, port=None):
        self.cfg = cfg; self.port = port or cfg.nex_port; self.store = store; self.ser = None
        self.cancel = threading.Event()

    def open(self):
        if self.ser is not None and self.ser.is_open: return
        try:
            import serial
        except ImportError:
            raise CommunicationError("pyserial is missing; run Start_MFCPT.bat")
        try:
            ser = serial.Serial(port=None, baudrate=self.cfg.nex_baud, timeout=.05,
                                write_timeout=self.cfg.serial_timeout, xonxoff=False, rtscts=False, dsrdtr=False)
            ser.dtr = True; ser.rts = True; ser.port = self.port; ser.open()
            self.ser = ser
            self.store.event("INFO", self.port, "Serial port opened", {"baud": self.cfg.nex_baud})
        except Exception as e:
            raise CommunicationError(f"Cannot open {self.port}: {e}") from e

    def exchange(self, command, cancel):
        self.open()
        term = b"\r\n" if self.cfg.terminator == "CRLF" else b"\r"
        frame = b"#" + command.encode("ascii") + term
        deadline = time.monotonic() + self.cfg.serial_timeout
        try:
            if cancel.is_set() or self.cancel.is_set(): raise CancelledError()
            # Stale bytes are recorded, then rejected, rather than silently associated with this request.
            if self.ser.in_waiting:
                orphan = self.ser.read(self.ser.in_waiting)
                self.store.wire(self.port, "ORPHAN_RX", orphan, self.cfg.nex_baud)
                if orphan.strip(b"\r\n \t"):
                    raise ProtocolError("Unexpected pending response; transaction resynchronization required")
            self.store.wire(self.port, "TX", frame, self.cfg.nex_baud)
            if self.ser.write(frame) != len(frame): raise CommunicationError("Incomplete serial write")
            data = bytearray()
            while time.monotonic() < deadline:
                if cancel.is_set() or self.cancel.is_set(): raise CancelledError()
                chunk = self.ser.read(min(512 - len(data), max(1, self.ser.in_waiting)))
                if chunk: data.extend(chunk)
                if data.endswith(term):
                    self.store.wire(self.port, "RX", data, self.cfg.nex_baud)
                    body = bytes(data[:-len(term)])
                    if b"\r" in body or b"\n" in body:
                        raise ProtocolError("Multiple/unexpected response lines")
                    try: return body.decode("ascii").strip()
                    except UnicodeDecodeError as e: raise ProtocolError("Non-ASCII NEX response") from e
                if len(data) >= 512: raise ProtocolError("Response longer than 512 bytes")
            self.store.wire(self.port, "PARTIAL_RX", data, self.cfg.nex_baud)
            raise CommunicationError("Response timeout" if not data else "Incomplete response before timeout")
        except BaseException:
            self.close()
            raise

    def request_cancel(self):
        self.cancel.set()
        if self.ser:
            for method in ("cancel_read", "cancel_write"):
                try: getattr(self.ser, method)()
                except Exception: pass

    def close(self):
        if self.ser:
            try: self.ser.close()
            except Exception: pass
        self.ser = None


class NEXBus:
    """One worker owns one physical port. Channel control never reads serial."""
    def __init__(self, transport, cfg, store):
        self.transport = transport; self.cfg = cfg; self.store = store
        self.condition = threading.Condition(); self.heap = []; self.counter = itertools.count()
        self.fault_epoch = 0; self.fault_reason = ""
        self.closed = False; self.thread = threading.Thread(target=self._run, name=f"NEX {cfg.nex_port}", daemon=False)
        self.thread.start()

    def submit(self, channel, op, value, cancel, priority=2, response_cfg=None, expected_epoch=None):
        future = Future()
        with self.condition:
            if self.closed: future.set_exception(CommunicationError("Bus closed")); return future
            if len(self.heap) >= 100: future.set_exception(CommunicationError("Serial request queue full")); return future
            epoch = self.fault_epoch if expected_epoch is None else expected_epoch
            heapq.heappush(self.heap, (priority, next(self.counter), future, channel, op, value, cancel, response_cfg or self.cfg, epoch))
            self.condition.notify()
        return future

    def _run(self):
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.heap)
                    if self.closed: break
                    priority, _, future, channel, op, value, cancel, response_cfg, epoch = heapq.heappop(self.heap)
                if cancel.is_set() or not future.set_running_or_notify_cancel():
                    if not future.done(): future.set_exception(CancelledError())
                    continue
                try:
                    if priority != 0 and op in ("SS", "SF") and epoch != self.fault_epoch:
                        raise CommunicationError("Queued output command invalidated by a shared serial bus fault")
                    if op == "RF": command = f"RF{channel}"
                    elif op == "SS":
                        # NEX documents ordinary decimal ASCII, not exponents.
                        decimal = format(number(value, 0, response_cfg.flow_max, "Flow setpoint"), ".6f").rstrip("0").rstrip(".")
                        command = f"SS{channel} {decimal or '0'}"
                    elif op == "SF": command = f"SF{channel} {1 if value else 0}"
                    else: raise ProtocolError("Unsupported command")
                    reply = self.transport.exchange(command, cancel)
                    if cancel.is_set(): raise CancelledError()
                    if reply == "INVALID": raise ProtocolError(f"NEX rejected unsupported command: {command}")
                    if reply == "?!": raise ProtocolError(f"NEX rejected parameter: {command}")
                    if op == "RF": result = FlowReading(parse_flow(reply, channel, response_cfg), time.time(), time.monotonic())
                    else:
                        ack = re.fullmatch(response_cfg.ack_pattern, reply) is not None
                        if not ack: raise ProtocolError(f"Command acceptance unconfirmed: {command!r}, reply={reply!r}")
                        result = Receipt(command, reply, True, time.time(), time.monotonic())
                    future.set_result(result)
                except BaseException as e:
                    if isinstance(e, (KeyboardInterrupt, SystemExit)): e = CommunicationError(str(e))
                    if not isinstance(e, CancelledError):
                        self.fault_reason = str(e); self.fault_epoch += 1
                    future.set_exception(e)
        finally:
            self.transport.close()
            with self.condition:
                for _, _, future, *_ in self.heap:
                    if not future.done(): future.set_exception(CancelledError())
                self.heap.clear()

    def close(self, timeout=3):
        with self.condition: self.closed = True; self.condition.notify_all()
        self.transport.request_cancel()
        self.thread.join(timeout)
        if self.thread.is_alive(): raise ControlError("Serial worker has not stopped")


class CPTReader:
    def __init__(self, cfg, latest, store, port=None):
        self.cfg = cfg; self.latest = latest; self.store = store; self.port = port or cfg.cpt_port
        self.stop_event = threading.Event(); self.ser = None; self.thread = threading.Thread(target=self._run, name=f"CPT{cfg.index}", daemon=False)
        self.thread.start()

    def _publish(self, data, parser):
        samples = parser.feed(data)
        for sample in samples:
            self.latest.publish(sample)
            if not self.store.pressure(self.cfg.index, sample): raise ControlError("Pressure recording failed")
        return bool(samples)

    def _read(self, parser, duration, require_stream=False):
        deadline = time.monotonic() + duration
        seen = False
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            data = self.ser.read(max(1, min(self.ser.in_waiting, 8192)))
            if data:
                self.store.wire(self.port, "RX", data, self.ser.baudrate)
                seen = self._publish(data, parser) or seen
                if require_stream and seen: return True
        return seen

    def _setup(self):
        parser = CPTParser(self.cfg)
        self.latest.set_status("Probing existing 230400-baud stream")
        self.ser.baudrate = 230400
        if self._read(parser, 1.2, require_stream=True): return parser
        self.latest.set_status("Initializing CPT (legacy capture profile)")
        self.ser.baudrate = 4800
        # Resynchronization is explicit and raw bytes are retained.
        if self.ser.in_waiting:
            self.store.wire(self.port, "SETUP_PENDING_RX", self.ser.read(self.ser.in_waiting), 4800)
        if not INIT_TRACE: raise ProtocolError("Embedded CPT initialization trace is missing")
        base = time.monotonic()
        for offset, hexcmd in INIT_TRACE:
            if self.stop_event.wait(max(0, base + offset - time.monotonic())): raise CancelledError()
            command = bytes.fromhex(hexcmd)
            self.store.wire(self.port, "TX", command, 4800)
            if self.ser.write(command) != len(command): raise CommunicationError("Incomplete CPT setup write")
            # Collect responses without adding a fixed wait to every recorded TX interval.
            until = time.monotonic() + .04
            while not self.stop_event.is_set() and time.monotonic() < until:
                data = self.ser.read(max(1, min(self.ser.in_waiting, 4096)))
                if data: self.store.wire(self.port, "SETUP_RX_UNVERIFIED", data, 4800)
        if self.stop_event.wait(1): raise CancelledError()
        self.ser.baudrate = 230400
        parser = CPTParser(self.cfg)
        if not self._read(parser, 4, require_stream=True):
            raise CommunicationError("No valid CPT stream after initialization; inspect serial.jsonl")
        return parser

    def _run(self):
        delay = .5
        while not self.stop_event.is_set() and not self.store.failed.is_set():
            try:
                import serial
                ser = serial.Serial(port=None, baudrate=230400, timeout=.025, write_timeout=.5)
                ser.dtr = True; ser.rts = False; ser.port = self.port; ser.open(); self.ser = ser
                parser = self._setup(); delay = .5
                self.latest.set_status("Receiving (legacy decode; checksum not verified)")
                last_good = time.monotonic()
                while not self.stop_event.is_set():
                    if self._read(parser, .1): last_good = time.monotonic()
                    if time.monotonic() - last_good > max(2, self.cfg.stale_seconds * 2):
                        raise CommunicationError("CPT valid-data timeout")
            except CancelledError: break
            except Exception as e:
                self.latest.set_status(f"CPT reconnect pending: {e}")
                self.store.event("ERROR", f"CPT{self.cfg.index}", str(e))
            finally:
                if self.ser:
                    try: self.ser.close()
                    except Exception: pass
                self.ser = None
            if self.stop_event.wait(delay): break
            delay = min(10, delay * 2)
        self.latest.set_status("CPT stopped")

    def close(self, timeout=3):
        self.stop_event.set()
        if self.ser:
            for method in ("cancel_read", "cancel_write"):
                try: getattr(self.ser, method)()
                except Exception: pass
        self.thread.join(timeout)
        if self.thread.is_alive(): raise ControlError("CPT reader has not stopped")


class DemoPlant:
    def __init__(self):
        self.lock = threading.Lock(); self.last = time.monotonic()
        self.channels = {i: {"setpoint": 0., "on": False, "flow": 0., "pressure": 0., "fault": ""} for i in range(1, 9)}

    def _step(self):
        now = time.monotonic(); dt = clamp(now - self.last, 0, 2); self.last = now
        for ch in self.channels.values():
            desired = ch["setpoint"] if ch["on"] else 0
            ch["flow"] += (desired - ch["flow"]) * (1 - math.exp(-dt / .35))
            desired_p = ch["flow"] * .22
            ch["pressure"] += (desired_p - ch["pressure"]) * (1 - math.exp(-dt / 2))

    def pressure(self, channel):
        with self.lock:
            self._step(); ch = self.channels[channel]
            if ch["fault"] == "pressure loss": return None
            return 999. if ch["fault"] == "high pressure" else ch["pressure"]

    def exchange(self, command):
        match = re.fullmatch(r"(RF|SS|SF)(\d+)(?: (.+))?", command)
        if not match: raise ProtocolError("Demo received invalid command")
        op, idx, value = match.groups(); idx = int(idx)
        with self.lock:
            self._step(); ch = self.channels[idx]
            if ch["fault"] == "MFC timeout": raise CommunicationError("Simulated MFC response timeout")
            if ch["fault"] == "bad reply": return "ERR channel 99"
            if op == "RF": return f"{ch['flow']:.4f}"
            if op == "SS": ch["setpoint"] = float(value)
            if op == "SF": ch["on"] = value == "1"
            return "OK"

    def fault(self, channel, kind):
        with self.lock: self.channels[channel]["fault"] = kind


class DemoNEXTransport:
    def __init__(self, plant, store): self.plant = plant; self.store = store
    def exchange(self, command, cancel):
        if cancel.wait(.005): raise CancelledError()
        self.store.wire("DEMO NEX", "TX", ("#" + command + "\r").encode())
        reply = self.plant.exchange(command)
        self.store.wire("DEMO NEX", "RX", (reply + "\r").encode())
        return reply
    def request_cancel(self): pass
    def close(self): pass


class DemoCPTReader:
    def __init__(self, cfg, latest, store, plant):
        self.cfg = cfg; self.latest = latest; self.store = store; self.plant = plant
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"Demo CPT{cfg.index}", daemon=False)
        self.thread.start()
    def _run(self):
        seq = 0; rng = random.Random(self.cfg.index)
        self.latest.set_status("SIMULATED pressure")
        while not self.stop_event.wait(.05):
            value = self.plant.pressure(self.cfg.mfc_channel)
            if value is not None:
                seq += 1
                p = PressureSample(seq, time.time(), time.monotonic(), max(0, value + rng.gauss(0, .025)), quality="simulated")
                self.latest.publish(p); self.store.pressure(self.cfg.index, p)
    def close(self, timeout=3):
        self.stop_event.set(); self.thread.join(timeout)
        if self.thread.is_alive(): raise ControlError("Simulation reader did not stop")


@dataclass(frozen=True)
class EquilibriumMap:
    signature: str
    points: tuple
    created: str
    source: str = "validated_scan"

    @classmethod
    def build(cls, points, cfg, demo=False, source="validated_scan"):
        if len(points) < 3: raise ValidationError("At least three stable scan points are required")
        ordered = sorted(points, key=lambda p: float(p["flow"]))
        clean = []
        for p in ordered:
            if not p.get("stable", False): raise ValidationError("Unstable scan point cannot be used for control")
            flow = number(p["flow"], 0, cfg.flow_max, "Map flow")
            pressure = number(p["pressure_mbar"], cfg.pressure_min, cfg.pressure_max, "Map pressure")
            if clean and (pressure <= clean[-1][0] + 1e-6 or flow <= clean[-1][1]):
                raise ValidationError("Map must increase in pressure and flow; repeat scan with appropriate steps")
            clean.append((pressure, flow))
        return cls(cfg.signature(demo), tuple(clean), datetime.now(timezone.utc).isoformat(), source)

    def interpolate(self, pressure):
        if not self.points or not self.points[0][0] <= pressure <= self.points[-1][0]:
            raise ValidationError("Target is outside the validated pressure-flow map")
        for (p0, f0), (p1, f1) in zip(self.points, self.points[1:]):
            if p0 <= pressure <= p1:
                gain = (f1 - f0) / (p1 - p0)
                return f0 + (pressure - p0) * gain, clamp(gain, .05, 20)
        raise ValidationError("Map interpolation failed")


class MapRepository:
    def __init__(self, root): self.root = Path(root) / "maps"; self.root.mkdir(parents=True, exist_ok=True)
    def save(self, mapping, cfg, scan_details):
        name = f"ch{cfg.index}_{datetime.now().strftime('%Y%m%d-%H%M%S')}_{uuid.uuid4().hex[:6]}.json"
        path = self.root / name
        atomic_json(path, {"schema": 2, "map": asdict(mapping), "config": asdict(cfg), "scan": scan_details})
        return path
    def load(self, cfg, demo=False):
        for path in sorted(self.root.glob(f"ch{cfg.index}_*.json"), reverse=True):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                saved = data["map"]
                if data.get("schema") != 2: continue
                if saved["signature"] != cfg.signature(demo):
                    original = ChannelConfig(**data["config"]).validate()
                    if (saved["signature"] != original.signature(demo, legacy=True)
                            or original.signature(demo) != cfg.signature(demo)):
                        continue
                points = [{"pressure_mbar": p, "flow": f, "stable": True} for p, f in saved["points"]]
                rebuilt = EquilibriumMap.build(points, cfg, demo, saved["source"])
                return replace(rebuilt, created=saved["created"])
            except (OSError, ValueError, KeyError, TypeError, ValidationError):
                continue
        return None


def window_stats(rows, now, seconds, min_count=10):
    recent = [(t, p) for t, p in rows if t >= now - seconds]
    if len(recent) < min_count or recent[-1][0] - recent[0][0] < seconds * .8:
        return None
    if now - recent[-1][0] > .5: return None
    times = [r[0] for r in recent]; values = [r[1] for r in recent]
    tm = statistics.mean(times); pm = statistics.mean(values)
    denom = sum((t - tm) ** 2 for t in times)
    slope = sum((t - tm) * (p - pm) for t, p in recent) / denom if denom else 0
    mid = len(values) // 2
    return {"mean": pm, "median": statistics.median(values), "std": statistics.stdev(values),
            "slope": slope, "mean_delta": statistics.mean(values[mid:]) - statistics.mean(values[:mid]),
            "n": len(recent), "duration": times[-1] - times[0]}


class PressureController:
    """Feedforward + bounded PI, with total-output slew and bumpless release."""
    def __init__(self, cfg): self.cfg = cfg; self.reset(0)
    def reset(self, output):
        self.output = output; self.filtered = None; self.integral = 0.; self.trim = 0.
        self.state = "SEEK"; self.lock_since = None; self.release_since = None
        self.target = None; self.history = deque(maxlen=1000); self.freeze_until = 0.
        self.last_sample_stamp = None
    def update(self, target, pressure, mapping, now, dt, actual, sample_mono=None):
        cfg = self.cfg; dt = clamp(dt, .001, .5)
        ff, slope_gain = mapping.interpolate(target)
        if self.target != target:
            self.state = "SEEK"; self.lock_since = None; self.release_since = None
            # Output slew already provides bumpless target changes. Preloading I
            # with output-FF would leave a persistent bias outside the I window.
            self.integral = 0.
            self.freeze_until = now + 3; self.history.clear(); self.target = target
        previous = pressure if self.filtered is None else self.filtered
        self.filtered = previous + dt / (cfg.filter_tau + dt) * (pressure - previous)
        dpdt = (self.filtered - previous) / dt
        stamp = now if sample_mono is None else sample_mono
        if stamp != self.last_sample_stamp:
            self.history.append((stamp, pressure))  # Raw fluctuations, unique measurement timestamps.
            self.last_sample_stamp = stamp
        stats = window_stats(self.history, now, 3)
        error = target - self.filtered
        effective = math.copysign(max(0, abs(error) - cfg.deadband), error)
        pterm = cfg.kp * slope_gain * effective
        tracking = actual is not None and abs(actual - self.output) <= cfg.flow_tolerance
        if self.state == "FREEZE":
            bad = abs(error) >= cfg.release_error or abs(dpdt) > .35 or stats is None or stats["std"] > .35
            self.release_since = (self.release_since or now) if bad else None
            if self.release_since is not None and now - self.release_since >= 1.5:
                self.state = "SEEK"; self.lock_since = None; self.release_since = None
                self.integral = clamp(self.output - ff - pterm, -cfg.trim_limit, cfg.trim_limit)
                self.freeze_until = now + 1
            else: return self.output
        proposed_i = self.integral
        if tracking and abs(dpdt) <= .35 and now >= self.freeze_until:
            proposed_i += cfg.ki * slope_gain * effective * dt
        proposed_i = clamp(proposed_i, -cfg.trim_limit, cfg.trim_limit)
        unconstrained = ff + pterm + proposed_i
        if not ((unconstrained > cfg.flow_max and effective > 0) or (unconstrained < 0 and effective < 0)
                or (pterm + proposed_i > cfg.trim_limit and effective > 0)
                or (pterm + proposed_i < -cfg.trim_limit and effective < 0)):
            self.integral = proposed_i
        self.trim = clamp(pterm + self.integral, -cfg.trim_limit, cfg.trim_limit)
        desired = clamp(ff + self.trim, 0, cfg.flow_max)
        self.output = clamp(desired, max(0, self.output - cfg.slew_per_second * dt), min(cfg.flow_max, self.output + cfg.slew_per_second * dt))
        stable = (tracking and stats is not None and abs(error) <= cfg.lock_error
                  and abs(dpdt) <= .15 and stats["std"] <= .2)
        self.lock_since = (self.lock_since or now) if stable else None
        if self.lock_since is not None and now - self.lock_since >= 3: self.state = "FREEZE"
        return self.output


class ScanState:
    def __init__(self, cfg):
        self.cfg = cfg
        steps = math.ceil((cfg.scan_max_flow - cfg.scan_min_flow) / cfg.scan_step)
        if steps + 1 > 2000: raise ValidationError("Scan grid too large; increase flow step")
        self.grid = [min(cfg.scan_min_flow + i * cfg.scan_step, cfg.scan_max_flow) for i in range(steps + 1)]
        self.index = 0; self.points = []; self.entered = None; self.stable_since = None
        self.point_started = None
        self.history = deque(maxlen=20000); self.finished = False
    @property
    def desired(self): return self.grid[self.index]
    def update(self, p, actual, acknowledged, now):
        cfg = self.cfg
        if self.point_started is None: self.point_started = now
        # Include the output ramp and ACK/flow tracking in a bounded stage.
        ramp_distance = self.grid[0] if self.index == 0 else self.grid[self.index] - self.grid[self.index - 1]
        ramp_allowance = ramp_distance / cfg.slew_per_second + 2 * cfg.flow_response_timeout
        if now - self.point_started > max(cfg.scan_timeout, ramp_allowance) + cfg.scan_timeout:
            raise ControlError("Scan step exceeded its ramp/stabilization deadline; scan stopped")
        if p.value >= cfg.scan_max_pressure:
            self.finished = True; return "limit"
        tracking = actual is not None and abs(actual - self.desired) <= cfg.flow_tolerance
        at_setpoint = acknowledged is not None and abs(acknowledged - self.desired) < .25
        if self.entered is None:
            if tracking and at_setpoint: self.entered = now
            return "ramping"
        if not tracking or not at_setpoint: self.stable_since = None
        if now - self.entered >= 5:
            if not self.history or self.history[-1][0] != p.mono: self.history.append((p.mono, p.value))
        stats = window_stats(self.history, now, cfg.scan_window)
        good = (stats is not None and tracking and at_setpoint and now - self.entered >= cfg.scan_dwell
                and abs(stats["slope"]) <= cfg.scan_slope and stats["std"] <= cfg.scan_std
                and abs(stats["mean_delta"]) <= cfg.scan_mean_delta)
        self.stable_since = (self.stable_since or now) if good else None
        if self.stable_since is not None and now - self.stable_since >= cfg.scan_hold:
            self.points.append({"flow": self.desired, "pressure_mbar": stats["median"], "stable": True, **stats})
            if self.index == len(self.grid) - 1: self.finished = True; return "done"
            self.index += 1; self.entered = None; self.stable_since = None; self.point_started = None; self.history.clear()
            return "next"
        if now - self.entered > cfg.scan_timeout:
            raise ControlError("Scan point did not stabilize; scan stopped and previous map preserved")
        return "waiting"


@dataclass
class RuntimeChannel:
    cfg: ChannelConfig
    latest: LatestPressure = field(default_factory=LatestPressure)
    state: str = "OFFLINE"
    message: str = "Disconnected"
    mode: str = "MANUAL"
    target: float = 150.
    manual: float = 0.
    reader: object = None
    bus: object = None
    port_key: str = ""
    cancel: threading.Event = field(default_factory=threading.Event)
    pending: object = None
    pending_op: object = None
    pending_since: float = 0.
    operations: deque = field(default_factory=deque)
    flow_actual: object = None
    flow_mono: float = 0.
    flow_commanded: object = None
    flow_ack: object = None
    flow_ack_mono: float = 0.
    requested: float = 0.
    next_poll: float = 0.
    next_command: float = 0.
    connect_at: float = 0.
    last_good_seq: int = 0
    pressure_history: deque = field(default_factory=lambda: deque(maxlen=2000))
    controller: object = None
    mapping: object = None
    scan: object = None
    after_start: str = "RUNNING"
    stop_reason: str = ""
    stop_latched: bool = False
    stop_deadline: float = 0.
    stop_ack_zero: bool = False
    stop_ack_off: bool = False
    stop_zero_mono: float = 0.
    stop_off_mono: float = 0.
    stop_attempts: int = 0
    next_stop_retry: float = 0.
    mismatch_since: object = None
    next_reconnect: float = 0.
    comm_errors: int = 0
    seen_bus_fault: int = 0
    cleanup_future: object = None
    cleanup_thread: object = None
    settings_pending: bool = False
    map_save_pending: bool = False


class Engine:
    """Only this coordinator mutates runtime state. The UI sends immutable requests."""
    def __init__(self, configs, root, demo=False, store=None):
        self.root = Path(root); self.demo = demo
        self.configs = [replace(c).validate() for c in configs]
        if [c.index for c in self.configs] != [1, 2, 3]:
            raise ValidationError("Settings must contain CH1, CH2, CH3 in that order")
        self.maps = MapRepository(root); self.plant = DemoPlant() if demo else None
        self.channels = {c.index: RuntimeChannel(c, controller=PressureController(c)) for c in self.configs}
        for rt in self.channels.values():
            rt.mapping = self.maps.load(rt.cfg, demo)
            if demo and rt.mapping is None:
                pts = [{"flow": rt.cfg.flow_max * fraction, "pressure_mbar": .22 * rt.cfg.flow_max * fraction, "stable": True}
                       for fraction in (0, .25, .5, .75, 1)]
                try: rt.mapping = EquilibriumMap.build(pts, rt.cfg, True, "simulation_model")
                except ValidationError:
                    # Unusual calibration ranges may not include the simulated
                    # plant. They still allow monitoring/manual use without
                    # leaking the already-created recording writer.
                    rt.mapping = None
        self.store = store or SessionStore(root, self.configs, demo)
        self.runtime_path = self.root / ("demo_runtime_settings.json" if demo else "runtime_settings.json")
        self._load_runtime_settings()
        self.buses = {}; self.owners = {}; self.cpt_owners = {}
        self.requests = queue.PriorityQueue(); self.counter = itertools.count()
        self.request_lock = threading.Lock(); self.accept_requests = True
        self.events = deque(maxlen=1000); self.view_lock = threading.Lock(); self.views = {}
        self.history = {i: deque(maxlen=40000) for i in self.channels}
        self.closing = False; self.close_deadline = 0.; self.closed = threading.Event(); self.close_error = ""
        self.next_record = 0.; self.next_disk_check = 0.
        self.file_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="File persistence")
        self.file_jobs = []
        self.settings_save = None; self.disk_check = None
        self.thread = threading.Thread(target=self._run, name="Control coordinator", daemon=False)
        self.thread.start()

    def request(self, action, channel=None, **payload):
        future = Future()
        with self.request_lock:
            if not self.accept_requests:
                future.set_exception(ControlError("Application closed")); return future
            self.requests.put((0 if action in ("stop", "stop_all", "shutdown", "disconnect") else 1,
                               next(self.counter), action, channel, payload, future))
        return future

    def _load_runtime_settings(self):
        if not self.runtime_path.exists(): return
        try:
            data = json.loads(self.runtime_path.read_text(encoding="utf-8"))
            if data.get("schema") != 1: raise ValidationError("Unsupported operating settings schema")
            for key, values in data.get("channels", {}).items():
                rt = self.channels[int(key)]
                if values.get("mode") not in ("MANUAL", "AUTO"): raise ValidationError("Invalid saved mode")
                rt.target = clamp(number(values["target"]), rt.cfg.pressure_min, rt.cfg.high_pressure_limit)
                rt.manual = clamp(number(values["manual"]), 0, rt.cfg.flow_max)
                # Settings are remembered, while start remains an explicit action.
                rt.mode = values["mode"]
        except (OSError, ValueError, KeyError, TypeError, ValidationError) as e:
            self.store.event("WARNING", "SETTINGS", "Saved operating settings could not be loaded", {"error": str(e)})

    def _runtime_settings(self, changed, mode, target, manual):
        settings = {str(idx): {"mode": r.mode, "target": r.target, "manual": r.manual}
                    for idx, r in self.channels.items()}
        settings[str(changed.cfg.index)] = {"mode": mode, "target": target, "manual": manual}
        return {"schema": 1, "channels": settings}

    def _submit_file(self, work, commit=lambda result: None, channel=None, label="File operation"):
        if len(self.file_jobs) >= 32:
            raise ControlError("File queue is full; wait for pending saves")
        completion = Future()
        self.file_jobs.append((self.file_worker.submit(work), commit, completion, channel, label))
        return completion

    def _poll_files(self):
        for job in list(self.file_jobs):
            work, commit, completion, channel, label = job
            if not work.done(): continue
            self.file_jobs.remove(job)
            try:
                commit(work.result())
            except Exception as exc:
                self.event("ERROR", channel, f"{label} failed: {exc}")
                completion.set_exception(exc)
            else:
                completion.set_result(True)

    def _settings_job(self, rt, work, commit):
        completion = self._submit_file(work, commit, rt.cfg.index, "Settings save")
        rt.settings_pending = True
        completion.add_done_callback(lambda done: setattr(rt, "settings_pending", False))
        self.settings_save = completion
        return completion

    def event(self, level, channel, message, details=None):
        source = "SYSTEM" if channel is None else f"CH{channel}"
        self.store.event(level, source, message, details)
        with self.view_lock: self.events.append((time.time(), level, source, message))

    def snapshot(self):
        with self.view_lock: return {k: dict(v) for k, v in self.views.items()}

    def plot_rows(self, channel, start, end):
        with self.view_lock: return [dict(x) for x in self.history[channel] if start <= x["wall"] <= end]

    def recent_events(self):
        with self.view_lock: return list(self.events)

    def _connect(self, rt):
        if rt.settings_pending: raise ValidationError("Wait for settings to finish saving")
        if rt.state != "OFFLINE": raise ValidationError("Channel is already connected; use Stop or Disconnect")
        if not rt.cfg.enabled: raise ValidationError("Channel is disabled in settings")
        cfg = rt.cfg.validate()
        inventory = [] if self.demo else serial_ports()
        nex = "DEMO" if self.demo else resolve_port(cfg.nex_port, cfg.nex_serial, cfg.nex_location, inventory)
        cpt = f"DEMO{cfg.index}" if self.demo else resolve_port(cfg.cpt_port, cfg.cpt_serial, cfg.cpt_location, inventory)
        key = nex.upper(); cptkey = cpt.upper()
        if not self.demo and key == cptkey: raise ValidationError("CPT and NEX cannot use the same physical port")
        if (key, cfg.mfc_channel) in self.owners: raise ValidationError("That NEX port/channel is already controlled")
        if cptkey in self.cpt_owners: raise ValidationError("CPT port already assigned to another channel")
        if key in self.cpt_owners or cptkey in self.buses: raise ValidationError("Port is already used by a different device")
        if key in self.buses:
            if self.buses[key].closed: raise ValidationError("Serial port cleanup is still running; wait before reconnecting")
            if all(self.channels[owner].state == "DISCONNECTING"
                   for (owner_port, _), owner in self.owners.items() if owner_port == key):
                raise ValidationError("NEX port is being released; wait for Disconnect to finish")
            old = self.buses[key].cfg
            if any(getattr(old, x) != getattr(cfg, x) for x in ("nex_baud", "terminator", "serial_timeout")):
                raise ValidationError("Channels sharing a NEX port must use the same serial settings")
        else:
            transport = DemoNEXTransport(self.plant, self.store) if self.demo else SerialNEXTransport(cfg, self.store, nex)
            self.buses[key] = NEXBus(transport, cfg, self.store)
        rt.latest = LatestPressure(); rt.flow_actual = None; rt.flow_mono = 0.
        rt.pressure_history.clear(); rt.last_good_seq = 0
        rt.cancel = threading.Event(); rt.operations.clear(); rt.pending = None
        rt.bus = self.buses[key]; rt.port_key = key
        rt.seen_bus_fault = rt.bus.fault_epoch
        self.owners[key, cfg.mfc_channel] = cfg.index; self.cpt_owners[cptkey] = cfg.index
        try:
            rt.reader = DemoCPTReader(cfg, rt.latest, self.store, self.plant) if self.demo else CPTReader(cfg, rt.latest, self.store, cpt)
        except Exception:
            self.owners.pop((key, cfg.mfc_channel), None); self.cpt_owners.pop(cptkey, None); rt.bus = None
            if not any(k[0] == key for k in self.owners): self.buses.pop(key).close()
            raise
        rt.state = "CONNECTING"; rt.message = "Initializing zero setpoint and OFF, then waiting for fresh pressure/flow"
        rt.connect_at = time.monotonic(); rt.next_poll = 0; rt.next_reconnect = 0
        rt.requested = 0.; rt.flow_ack = None; rt.flow_ack_mono = 0.; rt.flow_commanded = None
        rt.stop_ack_zero = False; rt.stop_ack_off = False; rt.stop_zero_mono = 0.; rt.stop_off_mono = 0.
        rt.operations.extend([("SS", 0., "connect"), ("SF", False, "connect"), ("RF", None, "connect")])
        self.event("INFO", cfg.index, "Connecting; initializing output to zero and OFF", {"CPT": cpt, "NEX": nex})

    def _halt(self, rt, reason="Stopped by user", fault=False):
        if rt.state in ("OFFLINE", "DISCONNECTING"): return
        if rt.state == "STOPPING":
            # Repeated Stop clicks must not restart the verification deadline
            # or cancel the stop commands already being processed.
            rt.stop_latched = rt.stop_latched or fault
            return
        rt.cancel.set()
        if rt.pending: rt.pending.cancel()
        rt.cancel = threading.Event(); rt.pending = None; rt.pending_op = None; rt.operations.clear()
        scan = rt.scan
        rt.scan = None; rt.state = "STOPPING"; rt.requested = 0.
        rt.stop_reason = reason; rt.stop_latched = fault; rt.stop_deadline = time.monotonic() + 5
        rt.stop_ack_zero = False; rt.stop_ack_off = False; rt.stop_attempts = 1
        rt.stop_zero_mono = 0.; rt.stop_off_mono = 0.
        rt.next_stop_retry = time.monotonic() + 1
        rt.operations.extend([("SS", 0., "stop"), ("SF", False, "stop")])
        rt.message = reason + "; verifying zero and OFF"
        self.event("ERROR" if fault else "INFO", rt.cfg.index, rt.message)
        if scan is not None:
            path = self.store.directory / f"scan_ch{rt.cfg.index}_{uuid.uuid4().hex[:6]}_partial.json"
            details = {"status": "interrupted", "reason": reason, "points": [dict(p) for p in scan.points]}
            try:
                self._submit_file(lambda: atomic_json(path, details), channel=rt.cfg.index, label="Partial scan save")
            except Exception as e:
                self.event("ERROR", rt.cfg.index, f"Partial scan could not be saved: {e}")

    def _disconnect(self, rt):
        if rt.state not in ("OFFLINE", "IDLE", "FAULT"):
            raise ValidationError("Stop output first, wait for stop verification, then disconnect")
        if rt.state == "OFFLINE": return
        rt.cancel.set()
        if rt.pending: rt.pending.cancel()
        rt.pending = None; rt.pending_op = None; rt.operations.clear()
        reader, bus = rt.reader, rt.bus
        close_bus = not any(k[0] == rt.port_key and owner != rt.cfg.index
                            and self.channels[owner].state != "DISCONNECTING" for k, owner in self.owners.items())
        completion = Future(); rt.cleanup_future = completion
        def cleanup():
            try:
                if reader: reader.close()
                if close_bus and bus: bus.close()
            except Exception as e: completion.set_exception(e)
            else: completion.set_result(True)
        rt.state = "DISCONNECTING"; rt.message = "Closing device workers; waiting for serial port release"
        rt.cleanup_thread = threading.Thread(target=cleanup, name=f"Disconnect CH{rt.cfg.index}", daemon=False)
        rt.cleanup_thread.start()

    def _finish_disconnect(self, rt):
        completion = rt.cleanup_future
        if completion is None or not completion.done(): return
        try: completion.result()
        except Exception as e:
            rt.state = "FAULT"; rt.message = f"Device worker shutdown failed; port remains reserved: {e}"
            self.event("ERROR", rt.cfg.index, rt.message)
            return
        rt.cleanup_future = None; rt.cleanup_thread = None; rt.reader = None
        self.owners.pop((rt.port_key, rt.cfg.mfc_channel), None)
        for key, owner in list(self.cpt_owners.items()):
            if owner == rt.cfg.index: self.cpt_owners.pop(key)
        if not any(k[0] == rt.port_key for k in self.owners): self.buses.pop(rt.port_key, None)
        rt.bus = None; rt.state = "OFFLINE"; rt.message = "Disconnected"
        self.event("INFO", rt.cfg.index, "Disconnected")

    def _fresh(self, rt, now=None, sample=Ellipsis):
        p = rt.latest.read() if sample is Ellipsis else sample
        # Capture the check time after the reader's sample. A sample arriving
        # during request handling is current, not a measurement from the future.
        now = time.monotonic() if now is None else now
        return (p is not None and 0 <= now - p.mono <= rt.cfg.stale_seconds,
                rt.flow_actual is not None and 0 <= now - rt.flow_mono <= max(1.5, rt.cfg.serial_timeout * 3, rt.cfg.poll_interval * 3))

    def _apply(self, rt, mode, target, manual):
        if mode not in ("MANUAL", "AUTO"): raise ValidationError("Choose MANUAL or AUTO")
        target = number(target, rt.cfg.pressure_min, rt.cfg.high_pressure_limit, "Target pressure")
        manual = number(manual, 0, rt.cfg.flow_max, "Manual flow")
        if mode == "AUTO":
            if rt.mapping is None: raise ValidationError("Run a valid AutoScan before selecting AUTO")
            rt.mapping.interpolate(target)
        if rt.state in ("STARTING", "SCANNING", "STOPPING"): raise ValidationError("Wait for the current operation or stop it")
        settings = self._runtime_settings(rt, mode, target, manual)
        def commit(result):
            changed_mode = mode != rt.mode
            rt.mode = mode; rt.target = target; rt.manual = manual
            if changed_mode: rt.controller.reset(rt.flow_ack if rt.flow_ack is not None else 0.)
            self.event("INFO", rt.cfg.index, "Settings applied", {"mode": mode, "target": target, "manual": manual})
        return self._settings_job(rt, lambda: atomic_json(self.runtime_path, settings), commit)

    def _start(self, rt, scan=False):
        if rt.settings_pending: raise ValidationError("Wait for settings to finish saving")
        if rt.map_save_pending: raise ValidationError("Wait for the scan map to finish saving")
        if self.store.failed.is_set(): raise ControlError("Recording is unavailable; output cannot start")
        if rt.state != "IDLE": raise ValidationError("Connect and wait for READY; clear any fault before starting")
        rt.cfg.validate()
        if not scan:
            if rt.mode not in ("MANUAL", "AUTO"): raise ValidationError("Choose MANUAL or AUTO")
            number(rt.target, rt.cfg.pressure_min, rt.cfg.high_pressure_limit, "Target pressure")
            number(rt.manual, 0, rt.cfg.flow_max, "Manual flow")
        now = time.monotonic()
        p = rt.latest.read()
        if not all(self._fresh(rt, sample=p)): raise ValidationError("Fresh pressure and flow are required")
        if p.value >= rt.cfg.high_pressure_limit: raise ValidationError("Pressure exceeds configured trip limit")
        if not scan and rt.mode == "AUTO":
            if rt.mapping is None: raise ValidationError("No validated map")
            rt.mapping.interpolate(rt.target)
        # An IDLE channel can have a read in flight. Let it finish before SS0;
        # cancelling/reopening here could misassociate a late numeric reply.
        rt.operations.clear()
        rt.scan = ScanState(rt.cfg) if scan else None
        rt.after_start = "SCANNING" if scan else "RUNNING"
        # ACK of SS0 is required before enabling flow. Fresh RF is checked again afterwards.
        rt.operations.extend([("SS", 0., "start"), ("SF", True, "start"), ("RF", None, "start")])
        rt.state = "STARTING"; rt.requested = 0.; rt.message = "Confirming zero setpoint before enabling output"
        rt.stop_ack_zero = False; rt.stop_ack_off = False; rt.stop_zero_mono = 0.; rt.stop_off_mono = 0.
        rt.controller.reset(0); rt.mismatch_since = None
        self.event("INFO", rt.cfg.index, "Starting AutoScan" if scan else "Starting output")

    def _handle(self, action, channel, payload):
        rt = self.channels.get(channel)
        if self.closing and action != "shutdown": raise ControlError("Application is shutting down")
        if action not in ("stop_all", "shutdown") and rt is None: raise ValidationError("Choose a channel 1..3")
        if action == "connect": self._connect(rt)
        elif action == "apply": return self._apply(rt, **payload)
        elif action == "start": self._start(rt)
        elif action == "scan": self._start(rt, True)
        elif action == "stop": self._halt(rt)
        elif action == "stop_all":
            for r in self.channels.values(): self._halt(r)
        elif action == "disconnect": self._disconnect(rt)
        elif action == "clear_fault":
            if rt.state != "FAULT": raise ValidationError("Channel has no latched fault")
            p = rt.latest.read()
            if not all(self._fresh(rt, sample=p)): raise ValidationError("Restore valid pressure and flow first")
            if p.value >= rt.cfg.high_pressure_limit: raise ValidationError("Pressure is still above the trip limit")
            verified_stop = (rt.stop_ack_zero and rt.stop_ack_off and abs(rt.flow_actual) <= rt.cfg.zero_tolerance
                             and rt.flow_mono >= max(rt.stop_zero_mono, rt.stop_off_mono))
            if not verified_stop:
                self._halt(rt, "Retrying verified stop", False)
            else:
                rt.state = "IDLE"; rt.message = "Ready; output off. Start explicitly to resume."
        elif action == "config":
            if rt.state != "OFFLINE": raise ValidationError("Disconnect this channel before changing device settings")
            cfg = replace(payload["config"]).validate()
            if cfg.index != rt.cfg.index: raise ValidationError("Channel index cannot change")
            proposed = list(self.configs); proposed[cfg.index - 1] = cfg
            def save():
                mapping = self.maps.load(cfg, self.demo)
                save_configs(self.root / "settings.json", proposed)
                return mapping
            def commit(mapping):
                rt.cfg = cfg; rt.controller = PressureController(cfg); rt.mapping = mapping
                self.configs = proposed
                self.store.put("configuration", (time.time(), cfg.index, json.dumps(asdict(cfg))))
                with self.view_lock: self.history[cfg.index].clear()
                self.event("INFO", cfg.index, "Device configuration saved", asdict(cfg))
            return self._settings_job(rt, save, commit)
        elif action == "demo_fault":
            if not self.demo: raise ValidationError("Fault injection is available only in DEMO")
            self.plant.fault(rt.cfg.mfc_channel, payload["kind"])
            self.event("WARNING", channel, "Simulation fault: " + (payload["kind"] or "cleared"))
        elif action == "shutdown":
            if not self.closing:
                self.closing = True; self.close_deadline = time.monotonic() + 6
                for r in self.channels.values(): self._halt(r, "Application shutdown")
        else: raise ValidationError("Unknown operation")

    def _dispatch(self, rt, operation, now):
        op, value, purpose = operation
        rt.pending_op = operation; rt.pending_since = now
        rt.pending = rt.bus.submit(rt.cfg.mfc_channel, op, value, rt.cancel,
                                  0 if purpose == "stop" else (1 if op != "RF" else 2),
                                  response_cfg=rt.cfg, expected_epoch=rt.seen_bus_fault)
        if op == "SS": rt.flow_commanded = float(value)

    def _complete(self, rt, now):
        if rt.pending is None: return
        if not rt.pending.done():
            if now - rt.pending_since > max(3, rt.cfg.serial_timeout * 8):
                if rt.state != "STOPPING": self._halt(rt, "Serial request deadline exceeded", True)
            return
        pending = rt.pending; operation = rt.pending_op; rt.pending = None; rt.pending_op = None
        op, value, purpose = operation
        try:
            result = pending.result()
            rt.comm_errors = 0
            if op == "RF": rt.flow_actual = result.value; rt.flow_mono = result.mono
            elif op == "SS":
                rt.flow_ack = float(value); rt.flow_ack_mono = result.mono
                if purpose in ("stop", "connect"):
                    rt.stop_ack_zero = float(value) == 0.; rt.stop_zero_mono = result.mono
                self.event("INFO", rt.cfg.index, "Setpoint acknowledged", {"value": value, "reply": result.reply})
            elif op == "SF" and purpose in ("stop", "connect"):
                rt.stop_ack_off = not value; rt.stop_off_mono = result.mono
            if purpose == "start" and op == "RF":
                if abs(rt.flow_actual) > rt.cfg.zero_tolerance: raise ControlError("Flow is not zero after startup sequence")
                rt.state = rt.after_start; rt.message = "AutoScan active" if rt.scan else "Output control active"
                rt.next_command = now; rt.mismatch_since = None
        except CancelledError:
            return
        except Exception as e:
            rt.comm_errors += 1
            self.event("ERROR", rt.cfg.index, f"{op} failed: {e}")
            if purpose == "stop":
                rt.message = f"STOP UNCONFIRMED: {e}"; rt.stop_latched = True
            elif rt.state in ("RUNNING", "SCANNING", "STARTING") or purpose == "connect":
                self._halt(rt, f"Communication fault: {e}", True)
            else:
                rt.message = f"NEX communication unavailable: {e}"
                rt.next_poll = now + min(5, .5 * 2 ** min(rt.comm_errors, 4))

    def _finish_scan(self, rt):
        scan = rt.scan
        cfg = replace(rt.cfg)
        completed = len(scan.points) == len(scan.grid)
        details = {"points": [dict(p) for p in scan.points], "grid": list(scan.grid), "completed": completed,
                   "stop_reason": "completed" if completed else "pressure_limit",
                   "finished_utc": datetime.now(timezone.utc).isoformat()}
        reason = ("AutoScan complete" if completed else
                  f"AutoScan stopped at pressure limit; {len(scan.points)}/{len(scan.grid)} points")
        rt.scan = None
        pending_reason = reason + "; map save pending"
        self._halt(rt, pending_reason)
        def finish_message(message):
            if rt.stop_reason == pending_reason:
                rt.stop_reason = message
                if rt.message.startswith(pending_reason):
                    rt.message = message + rt.message[len(pending_reason):]
        def save():
            atomic_json(self.store.directory / f"scan_ch{cfg.index}_{uuid.uuid4().hex[:6]}.json", details)
            mapping = EquilibriumMap.build(details["points"], cfg, self.demo)
            path = self.maps.save(mapping, cfg, details)
            warning = None
            try:
                with path.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as f:
                    writer = csv.writer(f); writer.writerow([f"flow_{cfg.flow_unit}", "pressure_mbar"])
                    writer.writerows((f, p) for p, f in mapping.points)
            except OSError as e:
                warning = str(e)
            return mapping, path, warning
        def commit(result):
            mapping, path, warning = result
            if rt.cfg.signature(self.demo) == mapping.signature:
                rt.mapping = mapping
            if warning:
                self.event("WARNING", cfg.index, f"Map saved as JSON; auxiliary CSV failed: {warning}")
            self.store.put("map_figure", (str(path.with_suffix(".png")), mapping.points, cfg.flow_unit))
            self.event("INFO", cfg.index, reason + ("; map saved" if completed else "; partial map saved"), {"path": str(path)})
        try:
            completion = self._submit_file(save, commit, cfg.index, "AutoScan map save; previous map preserved")
            rt.map_save_pending = True
            def finished(done):
                rt.map_save_pending = False
                suffix = "; map save failed; previous map preserved" if done.exception() else (
                    "; map saved" if completed else "; partial map saved")
                finish_message(reason + suffix)
            completion.add_done_callback(finished)
            return completion
        except Exception as e:
            finish_message(reason + "; map save failed; previous map preserved")
            self.event("ERROR", cfg.index, f"AutoScan map could not be saved: {e}; previous map preserved")

    def _tick_channel(self, rt, now, dt):
        if rt.state == "OFFLINE": return
        if rt.state == "DISCONNECTING":
            self._finish_disconnect(rt); return
        self._complete(rt, now)
        if rt.bus.fault_epoch != rt.seen_bus_fault:
            rt.seen_bus_fault = rt.bus.fault_epoch
            if rt.state in ("RUNNING", "SCANNING", "STARTING"):
                self._halt(rt, "Shared serial bus fault: " + rt.bus.fault_reason, True)
        p = rt.latest.read(); pressure_ok, flow_ok = self._fresh(rt, sample=p)
        if p and p.seq != rt.last_good_seq:
            rt.last_good_seq = p.seq; rt.pressure_history.append((p.mono, p.value))
        active = rt.state in ("RUNNING", "SCANNING", "STARTING")
        if active:
            reason = None
            if self.store.failed.is_set(): reason = "Recording failed: " + self.store.error
            elif not pressure_ok: reason = "Pressure measurement stale or missing"
            elif p.value >= rt.cfg.high_pressure_limit: reason = "Pressure trip limit reached"
            elif not flow_ok: reason = "Flow measurement stale or missing"
            if reason: self._halt(rt, reason, True)
        if rt.state == "CONNECTING":
            verified_off = rt.stop_ack_zero and rt.stop_ack_off and rt.flow_mono >= max(rt.stop_zero_mono, rt.stop_off_mono)
            if pressure_ok and flow_ok and verified_off and abs(rt.flow_actual) <= rt.cfg.zero_tolerance:
                rt.state = "IDLE"; rt.message = "Ready for monitoring; zero flow and OFF command confirmed"
                self.event("INFO", rt.cfg.index, rt.message)
            elif now - rt.connect_at > 25:
                rt.message = "Connection incomplete; waiting for verified zero/OFF and fresh pressure/flow"
        if rt.state == "STOPPING":
            verified_after_stop = rt.flow_mono >= max(rt.stop_zero_mono, rt.stop_off_mono)
            if rt.stop_ack_zero and rt.stop_ack_off and verified_after_stop and flow_ok and abs(rt.flow_actual) <= rt.cfg.zero_tolerance:
                rt.state = "FAULT" if rt.stop_latched else "IDLE"
                rt.message = rt.stop_reason + "; zero flow and OFF confirmed"
                rt.operations.clear(); rt.controller.reset(0)
                self.event("INFO", rt.cfg.index, rt.message)
            elif now >= rt.stop_deadline:
                rt.state = "FAULT"; rt.message = "STOP UNCONFIRMED — check equipment. " + rt.stop_reason
                rt.operations.clear()
                self.event("ERROR", rt.cfg.index, rt.message)
            elif not rt.operations and rt.pending is None and now >= rt.next_stop_retry and rt.stop_attempts < 3:
                if not rt.stop_ack_zero: rt.operations.append(("SS", 0., "stop"))
                if not rt.stop_ack_off: rt.operations.append(("SF", False, "stop"))
                rt.stop_attempts += 1; rt.next_stop_retry = now + 1
        if rt.state in ("RUNNING", "SCANNING"):
            if rt.state == "SCANNING":
                status = rt.scan.update(p, rt.flow_actual, rt.flow_ack, now)
                rt.message = f"Scan {rt.scan.index + 1}/{len(rt.scan.grid)}: {rt.scan.desired:g} {rt.cfg.flow_unit} ({status})"
                if rt.scan.finished: self._finish_scan(rt)
                else: desired = rt.scan.desired
            elif rt.mode == "MANUAL": desired = rt.manual
            else:
                # The controller advances at its own measured dt; the dispatch ramp below
                # independently limits commands relative to the last acknowledged output.
                desired = rt.controller.update(rt.target, p.value, rt.mapping, now, dt, rt.flow_actual, p.mono)
            if rt.state in ("RUNNING", "SCANNING"):
                rt.requested = desired
                if rt.flow_ack is not None and abs(rt.flow_actual - rt.flow_ack) > rt.cfg.flow_tolerance:
                    if rt.mismatch_since is None: rt.mismatch_since = now
                    elif now - rt.mismatch_since > rt.cfg.flow_response_timeout: self._halt(rt, "Actual flow does not follow commanded flow", True)
                else: rt.mismatch_since = None
                if rt.pending is None and not rt.operations and now >= rt.next_command and rt.state in ("RUNNING", "SCANNING"):
                    old = rt.flow_ack or 0.
                    step = rt.cfg.slew_per_second * min(.25, max(0., now - rt.flow_ack_mono))
                    output = clamp(desired, max(0, old - step), min(rt.cfg.flow_max, old + step))
                    if abs(output - old) >= .05:
                        rt.operations.append(("SS", output, "control"))
                    rt.next_command = now + .2
        # Reads are interleaved between output updates; there is no catch-up burst.
        if rt.pending is None:
            if rt.operations:
                self._dispatch(rt, rt.operations.popleft(), now)
            elif now >= rt.next_poll:
                self._dispatch(rt, ("RF", None, "poll"), now); rt.next_poll = now + rt.cfg.poll_interval

    def _publish(self, now, record):
        wall = time.time(); views = {}; rows = {}
        for idx, rt in self.channels.items():
            p = rt.latest.read(); pressure_ok, flow_ok = self._fresh(rt, sample=p)
            online = rt.state != "OFFLINE"
            pressure_ok = pressure_ok and online; flow_ok = flow_ok and online
            stats = window_stats(rt.pressure_history, now, 3)
            pressure = p.value if p and pressure_ok else None
            actual = rt.flow_actual if flow_ok else None
            age = max(0, now - p.mono) if p and online else None
            flow_age = max(0, now - rt.flow_mono) if rt.flow_mono and online else None
            target = rt.target if rt.mode == "AUTO" and rt.state in ("RUNNING", "STARTING") else None
            view = {"wall": wall, "channel": idx, "state": rt.state, "message": rt.message,
                    "name": rt.cfg.name, "pressure": pressure, "last_pressure": p.value if p else None,
                    "pressure_age": age, "flow_age": flow_age, "flow_actual": actual,
                    "flow_commanded": rt.flow_commanded if online else None,
                    "flow_acknowledged": rt.flow_ack if online else None, "flow_requested": rt.requested,
                    "target": target, "configured_target": rt.target, "manual": rt.manual, "mode": rt.mode,
                    "flow_unit": rt.cfg.flow_unit, "pressure_label": rt.cfg.pressure_label,
                    "pressure_std": stats["std"] if stats else None, "pressure_slope": stats["slope"] if stats else None,
                    "pressure_error": pressure - rt.target if pressure is not None and target is not None else None,
                    "filtered_pressure": rt.controller.filtered, "trim": rt.controller.trim,
                    "auto_state": rt.controller.state, "cpt_status": rt.latest.get_status(),
                    "map_range": (rt.mapping.points[0][0], rt.mapping.points[-1][0]) if rt.mapping else None,
                    "map_points": rt.mapping.points if rt.mapping else None,
                    "map_source": rt.mapping.source if rt.mapping else None,
                    "stop_confirmed": (rt.stop_ack_zero and rt.stop_ack_off and flow_ok
                                       and rt.flow_mono >= max(rt.stop_zero_mono, rt.stop_off_mono)
                                       and abs(rt.flow_actual) <= rt.cfg.zero_tolerance),
                    "enabled": rt.cfg.enabled, "demo": self.demo}
            views[idx] = view
            if record:
                rows[idx] = view
                if online:
                    self.store.telemetry((idx, wall, now, pressure, target, actual, rt.requested,
                        rt.flow_commanded, rt.flow_ack, rt.state, rt.mode, age, flow_age,
                        rt.controller.filtered, rt.controller.trim, rt.controller.state))
        with self.view_lock:
            self.views = views
            for idx, row in rows.items(): self.history[idx].append(row)

    def _run(self):
        last = time.monotonic()
        try:
            while True:
                now = time.monotonic()
                self._poll_files()
                for _ in range(30):
                    try:
                        request = self.requests.get_nowait()
                        _, _, action, idx, payload, future = request
                    except queue.Empty: break
                    if future.cancelled(): continue
                    if action in ("apply", "config") and self.settings_save and not self.settings_save.done():
                        self.requests.put(request)
                        break
                    if not future.set_running_or_notify_cancel(): continue
                    try:
                        result = self._handle(action, idx, payload)
                        if isinstance(result, Future):
                            def forward(done, target=future):
                                try: target.set_result(done.result())
                                except Exception as exc: target.set_exception(exc)
                            result.add_done_callback(forward)
                        else:
                            future.set_result(True)
                    except Exception as e:
                        self.event("ERROR", idx, str(e)); future.set_exception(e)
                now = time.monotonic(); dt = clamp(now - last, .001, .5); last = now
                for rt in self.channels.values():
                    try: self._tick_channel(rt, now, dt)
                    except Exception as e:
                        self.event("ERROR", rt.cfg.index, f"Control exception: {e}", {"trace": traceback.format_exc()})
                        if rt.state not in ("OFFLINE", "STOPPING", "FAULT"): self._halt(rt, str(e), True)
                if (now >= self.next_disk_check and len(self.file_jobs) < 32
                        and (self.disk_check is None or self.disk_check.done())):
                    self.next_disk_check = now + 30
                    def check_disk():
                        try: return shutil.disk_usage(self.root).free
                        except OSError as exc: return exc
                    def accept_disk(free):
                        if isinstance(free, OSError) or free < 100 * 1024 * 1024:
                            self.store.error = (f"Disk check failed: {free}" if isinstance(free, OSError)
                                                else "Less than 100 MB free disk space")
                            self.store.failed.set()
                    self.disk_check = self._submit_file(check_disk, accept_disk, label="Disk check")
                record = now >= self.next_record
                if record: self.next_record = now + .1
                self._publish(now, record)
                if self.closing and (all(r.state in ("OFFLINE", "IDLE", "FAULT") for r in self.channels.values()) or now >= self.close_deadline): break
                # Cooperative and bounded; GUI never joins this thread inside an event handler.
                time.sleep(max(.001, .05 - (time.monotonic() - now)))
        except BaseException as e:
            self.close_error = f"Coordinator failure: {e}"
            self.event("CRITICAL", None, self.close_error, {"trace": traceback.format_exc()})
        finally:
            with self.request_lock: self.accept_requests = False
            # Unexpected coordinator failure must still request zero/OFF, not just close ports.
            if not self.closing and any(r.state != "OFFLINE" for r in self.channels.values()):
                self.closing = True
                for rt in self.channels.values():
                    try: self._halt(rt, "Coordinator exiting unexpectedly", True)
                    except Exception as e: self.close_error += f"; emergency stop setup: {e}"
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and any(r.state == "STOPPING" for r in self.channels.values()):
                    for rt in self.channels.values():
                        try: self._tick_channel(rt, time.monotonic(), .05)
                        except Exception as e: self.close_error += f"; emergency stop: {e}"
                    time.sleep(.05)
            for rt in self.channels.values():
                rt.cancel.set()
                if rt.cleanup_thread:
                    rt.cleanup_thread.join(3)
                    if rt.cleanup_thread.is_alive(): self.close_error += f"; CH{rt.cfg.index} device cleanup still running"
                if rt.reader:
                    try: rt.reader.close()
                    except Exception as e: self.close_error += f"; {e}"
                verified_stop = (rt.stop_ack_zero and rt.stop_ack_off and rt.flow_actual is not None
                                 and rt.flow_mono >= max(rt.stop_zero_mono, rt.stop_off_mono)
                                 and abs(rt.flow_actual) <= rt.cfg.zero_tolerance)
                if rt.state != "OFFLINE" and not verified_stop:
                    self.close_error += f"; CH{rt.cfg.index} output stop not confirmed"
            for bus in self.buses.values():
                try: bus.close()
                except Exception as e: self.close_error += f"; {e}"
            # Device stops and port cleanup precede waiting for durable file writes.
            self.file_worker.shutdown(wait=True)
            self._poll_files()
            while True:
                try: *_, future = self.requests.get_nowait()
                except queue.Empty: break
                if not future.done(): future.set_exception(ControlError("Application closed"))
            self.store.event("ERROR" if self.close_error else "INFO", "SYSTEM", "Session ended", {"error": self.close_error})
            try:
                if not self.store.close(): self.close_error += "; " + self.store.error
            except Exception as e: self.close_error += f"; {e}"
            self.closed.set()

    def shutdown(self, timeout=15):
        if not self.closed.is_set(): self.request("shutdown")
        if not self.closed.wait(timeout): raise ControlError("Shutdown is still running; do not start another instance")
        self.thread.join(.1)


@contextmanager
def database_transaction(path, **options):
    """Commit or roll back a transaction, then always release the connection.

    SQLite's connection context manager only handles the transaction; it does
    not close the database file, which remains locked on Windows.
    """
    conn = sqlite3.connect(path, **options)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def read_only_database(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    try: yield conn
    finally: conn.close()


def history_info(path):
    with read_only_database(path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "telemetry" in tables:
            start, end = conn.execute("SELECT MIN(wall),MAX(wall) FROM telemetry").fetchone()
            channels = [r[0] for r in conn.execute("SELECT DISTINCT channel FROM telemetry ORDER BY channel")]
            metadata = json.loads(conn.execute("SELECT value FROM metadata WHERE key='session'").fetchone()[0])
            if "configurations" in tables:
                metadata["configurations"] = [{"wall": t, "channel": c, "config": json.loads(v)} for t,c,v in
                    conn.execute("SELECT wall,channel,config_json FROM configurations ORDER BY wall,id")]
            return {"start": start, "end": end, "channels": channels, "metadata": metadata, "kind": "v2"}
        if "samples" in tables:
            start, end = conn.execute("SELECT MIN(t_unix),MAX(t_unix) FROM samples").fetchone()
            return {"start": start, "end": end, "channels": [1], "metadata": {}, "kind": "legacy_pressure"}
        if "control_log" in tables:
            start, end = conn.execute("SELECT MIN(t_unix),MAX(t_unix) FROM control_log").fetchone()
            return {"start": start, "end": end, "channels": [1], "metadata": {}, "kind": "legacy_control"}
    raise ValidationError("Unsupported database; choose a MFCPT session or original samples/control database")


def history_plot(path, channel, start, end, max_points=2000):
    info = history_info(path); kind = info["kind"]
    if not start < end: raise ValidationError("Plot time range must be positive")
    width = (end - start) / max_points
    pressure = []; control = []
    with read_only_database(path) as conn:
        if kind == "v2":
            query = """SELECT CAST((wall-?)/? AS INTEGER),AVG(wall),AVG(value),MIN(value),MAX(value) FROM pressure
                       WHERE channel=? AND wall BETWEEN ? AND ?
                       GROUP BY CAST((wall-?)/? AS INTEGER) ORDER BY MIN(wall)"""
            pressure_bins = {row[0]: row[1:] for row in conn.execute(query, (start, width, channel, start, end, start, width))}
            query = """SELECT CAST((wall-?)/? AS INTEGER),AVG(wall),
                       CASE WHEN COUNT(pressure)=COUNT(*) THEN AVG(pressure) END,AVG(target),
                       CASE WHEN COUNT(flow_actual)=COUNT(*) THEN AVG(flow_actual) END,AVG(flow_acknowledged)
                       FROM telemetry WHERE channel=? AND wall BETWEEN ? AND ?
                       GROUP BY CAST((wall-?)/? AS INTEGER) ORDER BY MIN(wall)"""
            values = []
            for row in conn.execute(query, (start, width, channel, start, end, start, width)):
                bin_index, *record = row
                values.append(record)
                if record[1] is None:
                    # SQLite AVG skips NULLs. Preserve a recorded dropout even
                    # in a long-range display bin containing other valid data.
                    pressure_bins[bin_index] = (record[0], None, None, None)
            pressure = [pressure_bins[key] for key in sorted(pressure_bins)]
        elif kind == "legacy_pressure":
            pressure = conn.execute("""SELECT AVG(t_unix),AVG(pressure_mbar),MIN(pressure_mbar),MAX(pressure_mbar)
                FROM samples WHERE t_unix BETWEEN ? AND ? GROUP BY CAST((t_unix-?)/? AS INTEGER) ORDER BY MIN(t_unix)""",
                (start, end, start, width)).fetchall()
            values = []
        else:
            values = conn.execute("""SELECT AVG(t_unix),AVG(pressure_mbar),AVG(target_mbar),AVG(flow_actual),AVG(flow_sp)
                FROM control_log WHERE t_unix BETWEEN ? AND ? GROUP BY CAST((t_unix-?)/? AS INTEGER) ORDER BY MIN(t_unix)""",
                (start, end, start, width)).fetchall()
        for wall, p, target, actual, ack in values:
            control.append({"wall": wall, "pressure": p, "target": target, "flow_actual": actual, "flow_acknowledged": ack})
    return {"pressure": pressure, "control": control, "info": info, "bin_seconds": width}


def nan(value): return float("nan") if value is None else value


def range_config(metadata, channel, start, end):
    cfg = next((c for c in metadata.get("channels", []) if c["index"] == channel), {})
    mixed_flow = False; mixed_pressure = False
    pressure_fields = ("pressure_label", "cpt_a", "cpt_b", "pressure_reference",
                       "cpt_zero_status_is_measurement", "pressure_min", "pressure_max")
    for item in metadata.get("configurations", []):
        if item["channel"] != channel: continue
        if item["wall"] <= start: cfg = item["config"]
        elif item["wall"] <= end:
            if cfg:
                mixed_flow = mixed_flow or cfg.get("flow_unit") != item["config"].get("flow_unit")
                mixed_pressure = mixed_pressure or any(cfg.get(k) != item["config"].get(k) for k in pressure_fields)
            cfg = item["config"]
    result = dict(cfg)
    if mixed_flow: result["flow_unit"] = "mixed / see metadata"
    if mixed_pressure: result["pressure_label"] = "Mixed pressure calibration / basis - see metadata"
    return result


def gap_series(rows, key, origin, max_gap=1.):
    xs = []; ys = []; last = None
    for row in rows:
        t = row["wall"]
        if last is not None and t - last > max_gap:
            xs.append((last + t) / 2 - origin); ys.append(float("nan"))
        xs.append(t - origin); ys.append(nan(row.get(key))); last = t
    return xs, ys


def plot_locked(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with PLOT_LOCK: return function(*args, **kwargs)
    return wrapped


def history_view_range(first, last, offset, selected_window):
    """Keep the requested width at the recording end; leave missing time empty."""
    if selected_window == "All":
        return first, max(last, first + .1), 0.
    width = number(selected_window, .1, None, "History window")
    maximum_offset = max(0., last - first - width)
    start = first + clamp(offset, 0., maximum_offset)
    return start, start + width, maximum_offset


def history_inspect(path, channel, wall, start, end):
    """Find exact stored samples around a cursor, without display-bin averaging.

    Two index-friendly queries per stream avoid sorting an entire recording.
    Values beyond the freshness threshold are returned as missing, so a cursor
    in a measurement gap cannot silently show a distant old reading.
    """
    info = history_info(path); cfg = range_config(info["metadata"], channel, wall, wall)
    pressure_tolerance = max(.2, float(cfg.get("stale_seconds", 1.)))
    flow_tolerance = max(1.5, float(cfg.get("poll_interval", .2)) * 3,
                         float(cfg.get("serial_timeout", .4)) * 3)
    result = {"wall": wall, "pressure": None, "pressure_wall": None,
              "flow_actual": None, "flow_acknowledged": None, "flow_requested": None,
              "flow_commanded": None, "target": None, "control_wall": None,
              "flow_unit": cfg.get("flow_unit", "device unit")}
    with read_only_database(path) as conn:
        def nearest(table, columns, time_column, extra_sql="", extra_params=()):
            found = []
            for operator, order in (("<=", "DESC"), (">=", "ASC")):
                row = conn.execute(f"SELECT {time_column},{columns} FROM {table} WHERE {time_column} BETWEEN ? AND ? "
                    f"AND {time_column}{operator}? {extra_sql} ORDER BY {time_column} {order} LIMIT 1",
                    (start, end, wall, *extra_params)).fetchone()
                if row is not None: found.append(row)
            return min(found, key=lambda r: abs(r[0] - wall)) if found else None
        if info["kind"] == "v2":
            p = nearest("pressure", "value", "wall", "AND channel=?", (channel,))
            c = nearest("telemetry", "pressure,target,flow_actual,flow_acknowledged,flow_requested,flow_commanded", "wall", "AND channel=?", (channel,))
        elif info["kind"] == "legacy_pressure":
            p = nearest("samples", "pressure_mbar", "t_unix"); c = None
        else:
            p = None
            c = nearest("control_log", "pressure_mbar,target_mbar,flow_actual,flow_sp,NULL,NULL", "t_unix")
        if p is not None and abs(p[0] - wall) <= pressure_tolerance:
            result.update(pressure_wall=p[0], pressure=p[1])
        if c is not None and abs(c[0] - wall) <= flow_tolerance:
            result.update(control_wall=c[0], target=c[2], flow_actual=c[3],
                          flow_acknowledged=c[4], flow_requested=c[5], flow_commanded=c[6])
            if info["kind"] == "legacy_control" and abs(c[0] - wall) <= pressure_tolerance:
                result.update(pressure_wall=c[0], pressure=c[1])
    return result


def display_number(value, significant=6):
    """Retain small-pressure detail without presenting missing data as zero."""
    if value is None or not math.isfinite(value): return "—"
    return f"{value:.{significant}g}"


@plot_locked
def map_figure(points, unit, pressure_label="Pressure"):
    from matplotlib.figure import Figure
    figure = Figure(figsize=(6.4, 4.5), dpi=100, facecolor="white")
    ax = figure.subplots()
    ax.plot([f for p,f in points], [p for p,f in points], "o-", color="#17649a", lw=1.3, markersize=4)
    ax.set_xlabel(f"Flow ({unit})"); ax.set_ylabel("Pressure (mbar)")
    ax.set_title(pressure_label, loc="left", fontsize=9, color="#526376", pad=12)
    ax.spines[["top", "right"]].set_visible(False)
    ax.grid(True, color="#e4e9ef", lw=.6)
    figure.tight_layout()
    return figure


class TrendFigure:
    """Fixed-width live axis; timestamps never get re-based to the oldest sample."""
    @plot_locked
    def __init__(self, figsize=(8.5, 5.3), dpi=100):
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=figsize, dpi=dpi, facecolor="white")
        self.axes = self.figure.subplots(2, 1, sharex=True)
        self.figure.subplots_adjust(left=.11, right=.97, bottom=.13, top=.94, hspace=.18)
        ap, af = self.axes
        self.p_line, = ap.plot([], [], color="#17649a", lw=1.4, label="Measured pressure")
        self.target_line, = ap.plot([], [], color="#b86b20", ls="--", lw=1.1, drawstyle="steps-post", label="Target")
        self.flow_line, = af.plot([], [], color="#087f71", lw=1.4, label="Measured flow")
        self.set_line, = af.plot([], [], color="#666b76", ls="--", lw=1.1, drawstyle="steps-post", label="Acknowledged setpoint")
        for ax in self.axes:
            ax.spines[["top", "right"]].set_visible(False)
            ax.spines[["bottom", "left"]].set_color("#7c8491")
            ax.tick_params(labelsize=9, colors="#354151")
            ax.grid(True, color="#e4e9ef", lw=.6)
            ax.legend(loc="upper left", frameon=False, fontsize=8, ncols=2)
            ax.set_ylim(0, 1)
        ap.set_ylabel("Pressure (mbar)"); af.set_ylabel("Flow (device unit)")
        self.envelope = None; self.target_band = None; self._limits = [None, None]
        self.cursor_lines = [ax.axvline(0, color="#526376", lw=.8, ls=":", visible=False) for ax in self.axes]

    @plot_locked
    def update(self, rows, end, window, unit="device unit", live=True, autoscale=True, pressure_rows=None,
               target_tolerance=0., pressure_label="Pressure"):
        if window <= 0: raise ValidationError("Time window must be positive")
        start = end - window
        rows = [r for r in rows if start <= r["wall"] <= end]
        origin = end if live else start
        max_gap = 1. if live else max(1., window / 500)
        if pressure_rows is None:
            xp, yp = gap_series(rows, "pressure", origin, max_gap)
        else:
            pressure_rows = [r for r in pressure_rows if start <= r[0] <= end]
            prows = [{"wall": r[0], "pressure": r[1]} for r in pressure_rows]
            xp, yp = gap_series(prows, "pressure", origin, max(1, window / 500))
        xt, yt = gap_series(rows, "target", origin, max_gap)
        xf, yf = gap_series(rows, "flow_actual", origin, max_gap)
        xs, ys = gap_series(rows, "flow_acknowledged", origin, max_gap)
        self.p_line.set_data(xp, yp); self.target_line.set_data(xt, yt)
        self.flow_line.set_data(xf, yf); self.set_line.set_data(xs, ys)
        if self.envelope is not None: self.envelope.remove(); self.envelope = None
        if self.target_band is not None: self.target_band.remove(); self.target_band = None
        if target_tolerance > 0 and any(math.isfinite(v) for v in yt):
            self.target_band = self.axes[0].fill_between(xt, [v - target_tolerance for v in yt],
                [v + target_tolerance for v in yt], step="post", color="#b86b20", alpha=.12, linewidth=0)
        if pressure_rows:
            # Min/max envelope keeps short excursions visible after history binning.
            envelope_rows = [{"wall": r[0], "lo": r[2], "hi": r[3]} for r in pressure_rows]
            xe, lo = gap_series(envelope_rows, "lo", origin, max_gap)
            _, hi = gap_series(envelope_rows, "hi", origin, max_gap)
            self.envelope = self.axes[0].fill_between(xe, lo, hi, color="#17649a", alpha=.15, linewidth=0)
        self.axes[1].set_ylabel(f"Flow ({unit})")
        self.axes[0].set_title(pressure_label, loc="left", fontsize=9, color="#526376", pad=9)
        self.axes[1].set_xlabel("Time before current view (s)" if live else "Time from selected range start (s)")
        self.axes[1].set_xlim((-window, 0) if live else (0, window))
        target_values = [v + d for v in yt for d in (-target_tolerance, target_tolerance)]
        for i, values in enumerate((yp + yt + target_values + ([r[j] for r in pressure_rows for j in (2, 3)] if pressure_rows else []), yf + ys)):
            good = [v for v in values if v is not None and math.isfinite(v)]
            if good and (autoscale or self._limits[i] is None):
                lo, hi = min(good), max(good)
                margin = max(.001, max(abs(lo), abs(hi)) * .015, (hi - lo) * .15)
                wanted = (lo - margin, hi + margin)
                old = self._limits[i]
                # Hysteresis avoids a vibrating Y axis but responds immediately to excursions.
                if old is None or wanted[0] < old[0] or wanted[1] > old[1] or (wanted[1] - wanted[0]) < .45 * (old[1] - old[0]):
                    self._limits[i] = wanted
            if self._limits[i]: self.axes[i].set_ylim(*self._limits[i])
        return self.figure

    @plot_locked
    def reset_limits(self): self._limits = [None, None]

    @plot_locked
    def set_cursor(self, x=None):
        for line in self.cursor_lines:
            line.set_visible(x is not None)
            if x is not None: line.set_xdata([x, x])


def export_recording(db_path, destination, channel, start, end, formats=("png", "pdf", "svg")):
    """Streaming raw CSV export plus plotted range; source database is never changed."""
    destination = Path(destination); destination.mkdir(parents=True, exist_ok=True)
    info = history_info(db_path)
    cfg = range_config(info["metadata"], channel, start, end)
    prefix = f"CH{channel}_{datetime.fromtimestamp(start).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    created = []
    with read_only_database(db_path) as conn:
        if info["kind"] == "v2":
            selections = [("pressure", "SELECT * FROM pressure WHERE channel=? AND wall BETWEEN ? AND ? ORDER BY id", (channel, start, end)),
                          ("control", "SELECT * FROM telemetry WHERE channel=? AND wall BETWEEN ? AND ? ORDER BY id", (channel, start, end)),
                          ("events", "SELECT * FROM events WHERE wall BETWEEN ? AND ? ORDER BY id", (start, end))]
        else:
            table = "samples" if info["kind"] == "legacy_pressure" else "control_log"
            selections = [(table, f"SELECT * FROM {table} WHERE t_unix BETWEEN ? AND ? ORDER BY t_unix", (start, end))]
        for label, query, params in selections:
            cursor = conn.execute(query, params); path = destination / f"{prefix}_{label}.csv"
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f); writer.writerow([d[0] for d in cursor.description])
                while True:
                    block = cursor.fetchmany(5000)
                    if not block: break
                    writer.writerows(block)
            created.append(path)
    plot = history_plot(db_path, channel, start, end)
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    chart = TrendFigure(figsize=(7.2, 5), dpi=100); FigureCanvasAgg(chart.figure)
    chart.update(plot["control"], end, end - start, cfg.get("flow_unit", "device unit"), live=False,
                 pressure_rows=plot["pressure"], target_tolerance=cfg.get("lock_error", 0.),
                 pressure_label=cfg.get("pressure_label", "Pressure"))
    for fmt in formats:
        if fmt not in ("png", "pdf", "svg"): raise ValidationError("Unsupported figure format")
        path = destination / f"{prefix}.{fmt}"
        with PLOT_LOCK:
            chart.figure.savefig(path, dpi=300 if fmt == "png" else 100, facecolor="white")
        created.append(path)
    metadata = destination / f"{prefix}_metadata.json"
    atomic_json(metadata, {"source": str(Path(db_path).resolve()), "channel": channel, "start_unix": start,
        "end_unix": end, "figure_bin_seconds": plot["bin_seconds"], "raw_csv_is_unbinned": True,
        "source_metadata": info["metadata"], "exported_utc": datetime.now(timezone.utc).isoformat()})
    created.append(metadata)
    return created


def diagnostics_archive(store, root, destination, views):
    """SQLite online backup includes WAL contents; copying the live .sqlite alone does not."""
    destination = Path(destination)
    staging = Path(root) / ("diagnostic_" + uuid.uuid4().hex)
    staging.mkdir()
    try:
        atomic_json(staging / "status.json", {"version": VERSION, "python": sys.version, "platform": sys.platform,
                                            "views": views, "recording_error": store.error, "ports": serial_ports()})
        for name in ("settings.json",):
            path = Path(root) / name
            if path.exists(): shutil.copy2(path, staging / name)
        for path in store.directory.glob("*"):
            if path.suffix in (".json", ".log", ".jsonl") or re.search(r"\.(?:log|jsonl)\.\d+$", path.name):
                shutil.copy2(path, staging / path.name)
        with read_only_database(store.db_path) as source, database_transaction(staging / "session.sqlite") as target:
            source.backup(target, pages=1000)
        with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in staging.iterdir(): archive.write(path, path.name)
        return destination
    finally:
        shutil.rmtree(staging)


def run_gui(engine):
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog, font as tkfont
    from concurrent.futures import ThreadPoolExecutor
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg as BaseTkCanvas

    class FigureCanvasTkAgg(BaseTkCanvas):
        @plot_locked
        def draw(self): return super().draw()

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title(f"MFCPT {VERSION}" + ("  |  SIMULATION" if engine.demo else "  |  Laboratory control"))
            self.geometry("1280x850"); self.minsize(1050, 730)
            self.configure(bg="#edf1f5")
            self.engine = engine; self.current = 1; self.pending = []
            self.start_generation = {i: 0 for i in (1, 2, 3)}
            self.closing = False; self.paused_end = None; self.last_plot = 0.; self.cards = {}
            self.paused_rows = None
            self.digit_font = tkfont.Font(family="Consolas", size=23, weight="bold")
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="History/export")
            self.jobs = []; self.last_log = None; self.status_until = 0.
            self.style = ttk.Style(self)
            if "clam" in self.style.theme_names(): self.style.theme_use("clam")
            self.style.configure("TFrame", background="#edf1f5")
            self.style.configure("TLabel", background="#edf1f5", font=("Segoe UI", 10))
            self.style.configure("TButton", padding=(10, 6), font=("Segoe UI", 10))
            self.style.configure("TNotebook", background="#edf1f5")
            self.status = tk.StringVar(value="Connect sets flow to zero and OFF, then verifies measurements. Start enables output.")
            self._build()
            self.select_channel(1)
            self.protocol("WM_DELETE_WINDOW", self.on_close)
            self.after(100, self.poll)

        def _build(self):
            header = ttk.Frame(self); header.pack(fill="x", padx=16, pady=(12, 6))
            ttk.Label(header, text="MFCPT", font=("Segoe UI", 20, "bold")).pack(side="left")
            ttk.Label(header, text="  PRESSURE / FLOW" + ("  •  SIMULATED DATA" if engine.demo else ""), foreground="#526376").pack(side="left")
            ttk.Button(header, text="STOP ALL", command=lambda: self.send("stop_all")).pack(side="right")
            ttk.Button(header, text="Diagnostics", command=self.diagnostics).pack(side="right", padx=5)
            ttk.Button(header, text="Open recording", command=self.open_history).pack(side="right", padx=5)
            cardrow = ttk.Frame(self); cardrow.pack(fill="x", padx=16, pady=6)
            for idx in (1, 2, 3):
                cardrow.columnconfigure(idx - 1, weight=1, uniform="channel")
                card = tk.Frame(cardrow, bg="white", highlightbackground="#ccd5df", highlightthickness=1, padx=12, pady=10)
                card.grid(row=0, column=idx - 1, sticky="nsew", padx=(0, 8) if idx < 3 else 0)
                title = tk.Label(card, text=f"CH{idx}", bg="white", fg="#233346", font=("Segoe UI", 12, "bold"), anchor="w")
                title.grid(row=0, column=0, columnspan=3, sticky="w")
                labels = []
                for col, (caption, color) in enumerate((("PRESSURE · mbar", "#17649a"), ("ACTUAL FLOW", "#087f71"), ("SETPOINT · ACK", "#556274"))):
                    card.columnconfigure(col, weight=1)
                    tk.Label(card, text=caption, bg="white", fg="#687789", font=("Segoe UI", 8)).grid(row=1, column=col, sticky="w", pady=(8, 0))
                    label = tk.Label(card, text="—", bg="white", fg=color, font=self.digit_font, width=1, anchor="w")
                    label.grid(row=2, column=col, sticky="ew", padx=(0, 8)); labels.append(label)
                state = tk.Label(card, text="DISCONNECTED", bg="white", fg="#687789", font=("Segoe UI", 9), anchor="w")
                state.grid(row=3, column=0, columnspan=3, sticky="w", pady=(5, 0))
                age = tk.Label(card, text="", bg="white", fg="#687789", font=("Segoe UI", 8), anchor="w")
                age.grid(row=4, column=0, columnspan=3, sticky="w")
                self.cards[idx] = (title, labels, state, age, card)
                for widget in [card, title, state, age] + labels:
                    widget.bind("<Button-1>", lambda e, i=idx: self.select_channel(i))
            body = ttk.Frame(self); body.pack(fill="both", expand=True, padx=16, pady=(6, 8))
            left_shell = ttk.Frame(body, width=290); left_shell.pack(side="left", fill="y", padx=(0, 14)); left_shell.pack_propagate(False)
            left_canvas = tk.Canvas(left_shell, bg="#edf1f5", highlightthickness=0, width=270)
            left_scroll = ttk.Scrollbar(left_shell, orient="vertical", command=left_canvas.yview)
            left_scroll.pack(side="right", fill="y"); left_canvas.pack(side="left", fill="both", expand=True)
            left_canvas.configure(yscrollcommand=left_scroll.set)
            left = ttk.Frame(left_canvas)
            left_window = left_canvas.create_window((0, 0), window=left, anchor="nw")
            left.bind("<Configure>", lambda e: left_canvas.configure(scrollregion=left_canvas.bbox("all")))
            left_canvas.bind("<Configure>", lambda e: left_canvas.itemconfigure(left_window, width=e.width))
            right = ttk.Frame(body); right.pack(side="left", fill="both", expand=True)
            picker = ttk.Frame(left); picker.pack(fill="x", pady=(0, 6))
            self.chvar = tk.IntVar(value=1)
            for i in (1, 2, 3):
                ttk.Radiobutton(picker, text=f"CH{i}", variable=self.chvar, value=i, command=lambda: self.select_channel(self.chvar.get())).pack(side="left", padx=5)
            ttk.Button(left, text="Device / control settings", command=self.settings).pack(fill="x", pady=3)
            connection = ttk.Frame(left); connection.pack(fill="x", pady=3)
            ttk.Button(connection, text="Connect", command=lambda: self.send("connect", self.current)).pack(side="left", expand=True, fill="x")
            ttk.Button(connection, text="Disconnect", command=lambda: self.send("disconnect", self.current)).pack(side="left", expand=True, fill="x", padx=(4, 0))
            ttk.Label(left, text="Connect initializes 0 / OFF and verifies fresh pressure and zero flow.",
                      foreground="#687789", wraplength=265).pack(fill="x", pady=(3, 0))
            ttk.Separator(left).pack(fill="x", pady=10)
            ttk.Label(left, text="CONTROL", font=("Segoe UI", 10, "bold")).pack(anchor="w")
            self.mode = tk.StringVar(value="MANUAL")
            ttk.Combobox(left, textvariable=self.mode, values=("MANUAL", "AUTO"), state="readonly").pack(fill="x", pady=5)
            self.target = tk.StringVar(value="150"); self.manual = tk.StringVar(value="0")
            for label, var in (("Target pressure (mbar)", self.target), ("Manual flow (device unit)", self.manual)):
                field_label = ttk.Label(left, text=label); field_label.pack(anchor="w", pady=(5, 2))
                if var is self.manual: self.manual_label = field_label
                entry = ttk.Entry(left, textvariable=var, font=("Consolas", 13)); entry.pack(fill="x")
                entry.bind("<Return>", lambda e: self.apply())
            ttk.Button(left, text="Apply settings", command=self.apply).pack(fill="x", pady=(8, 3))
            ttk.Label(left, text="Edited values take effect on Apply or Enter.", foreground="#687789", wraplength=265).pack(fill="x")
            ttk.Button(left, text="START OUTPUT", command=lambda: self.apply(start=True)).pack(fill="x", pady=3)
            ttk.Button(left, text="STOP OUTPUT", command=lambda: self.send("stop", self.current)).pack(fill="x", pady=3)
            ttk.Button(left, text="Clear fault / verify stop", command=lambda: self.send("clear_fault", self.current)).pack(fill="x", pady=3)
            ttk.Button(left, text="AutoScan pressure–flow map", command=self.start_scan).pack(fill="x", pady=(8, 3))
            ttk.Button(left, text="View pressure–flow map", command=self.show_map).pack(fill="x", pady=3)
            self.detail = tk.StringVar(value="")
            ttk.Label(left, textvariable=self.detail, wraplength=265, justify="left", foreground="#425669").pack(fill="x", pady=10)
            if engine.demo:
                self.fault = tk.StringVar(value="")
                ttk.Label(left, text="Simulation fault").pack(anchor="w")
                ttk.Combobox(left, textvariable=self.fault, values=("", "pressure loss", "MFC timeout", "bad reply", "high pressure"), state="readonly").pack(fill="x")
                ttk.Button(left, text="Inject / clear", command=lambda: self.send("demo_fault", self.current, kind=self.fault.get())).pack(fill="x", pady=4)
            graphbar = ttk.Frame(right); graphbar.pack(fill="x", pady=(0, 5))
            ttk.Label(graphbar, text="Time window").pack(side="left")
            self.window = tk.StringVar(value="60 s")
            ttk.Combobox(graphbar, textvariable=self.window, values=("20 s", "60 s", "300 s", "900 s", "1800 s"), width=8, state="readonly").pack(side="left", padx=6)
            self.pause_button = ttk.Button(graphbar, text="Pause graph", command=self.pause); self.pause_button.pack(side="left")
            self.auto_y = tk.BooleanVar(value=True)
            ttk.Checkbutton(graphbar, text="Auto Y", variable=self.auto_y).pack(side="left", padx=8)
            ttk.Button(graphbar, text="Export view", command=self.export_live).pack(side="right")
            self.chart = TrendFigure()
            self.canvas = FigureCanvasTkAgg(self.chart.figure, master=right)
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.graph_note = ttk.Label(right, text="Fixed time width · right edge = now. Graph pause keeps the digits live.", foreground="#687789", wraplength=650)
            self.graph_note.pack(fill="x", pady=(4, 0))
            right.bind("<Configure>", lambda e: self.graph_note.configure(wraplength=max(300, e.width - 8)))
            self.logtext = tk.Text(self, height=4, state="disabled", font=("Consolas", 9), bg="#f7f9fb", fg="#425669", relief="flat")
            self.logtext.pack(fill="x", padx=16, pady=(0, 4))
            ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w", padding=5).pack(fill="x")

        def select_channel(self, idx):
            self.current = idx; self.chvar.set(idx); self.chart.reset_limits()
            view = engine.snapshot().get(idx)
            if view:
                self.mode.set(view["mode"]); self.target.set(f"{view['configured_target']:g}"); self.manual.set(f"{view['manual']:g}")
            else:
                cfg = engine.configs[idx - 1]
                self.mode.set("MANUAL"); self.target.set("150"); self.manual.set("0")
            self.manual_label.configure(text=f"Manual flow ({engine.configs[idx - 1].flow_unit})")

        def send(self, action, channel=None, on_success=None, **payload):
            if action == "stop_all":
                for idx in self.start_generation: self.start_generation[idx] += 1
            elif action in ("stop", "disconnect") and channel in self.start_generation:
                self.start_generation[channel] += 1
            future = engine.request(action, channel, **payload)
            self.pending.append((future, on_success))

        def apply(self, start=False):
            idx = self.current
            self.start_generation[idx] += 1
            generation = self.start_generation[idx]
            def start_if_current():
                if not self.closing and self.start_generation[idx] == generation:
                    self.send("start", idx)
            self.send("apply", idx, mode=self.mode.get(), target=self.target.get(), manual=self.manual.get(),
                      on_success=start_if_current if start else None)

        def start_scan(self):
            cfg = engine.configs[self.current - 1]
            if messagebox.askokcancel("AutoScan", f"CH{self.current}: sweep {cfg.scan_min_flow:g} to {cfg.scan_max_flow:g} {cfg.flow_unit}\n"
                    f"Step {cfg.scan_step:g}; stop at {cfg.scan_max_pressure:g} mbar.\n"
                    "Output is stopped after completion or failure. Start control explicitly afterwards.", parent=self):
                self.send("scan", self.current)

        def show_map(self):
            view = engine.snapshot().get(self.current, {})
            if not view.get("map_points"):
                messagebox.showinfo("Pressure–flow map", "No validated map is available for this setup.", parent=self); return
            win = tk.Toplevel(self); win.title(f"CH{self.current} pressure–flow map"); win.geometry("720x530")
            ttk.Label(win, text=f"Source: {view['map_source']}", padding=10).pack(fill="x")
            canvas = FigureCanvasTkAgg(map_figure(view["map_points"], view["flow_unit"], view["pressure_label"]), master=win)
            canvas.get_tk_widget().pack(fill="both", expand=True); canvas.draw_idle(); win.map_canvas = canvas

        def pause(self):
            self.paused_end = time.time() if self.paused_end is None else None
            self.paused_rows = ({i: engine.plot_rows(i, self.paused_end - 1800, self.paused_end)
                                 for i in (1, 2, 3)} if self.paused_end is not None else None)
            self.pause_button.configure(text="Resume live" if self.paused_end else "Pause graph")
            self.last_plot = 0.

        def job(self, func, success): self.jobs.append((self.pool.submit(func), success))

        def export_live(self):
            directory = filedialog.askdirectory(title="Export CSV and figures", parent=self)
            if not directory: return
            end = self.paused_end or time.time(); start = end - float(self.window.get().split()[0]); channel = self.current
            self.status.set("Exporting recording and figures…")
            self.job(lambda: export_recording(engine.store.db_path, directory, channel, start, end),
                     lambda paths: self.status.set(f"Exported {len(paths)} files to {directory}"))

        def diagnostics(self):
            path = filedialog.asksaveasfilename(title="Save diagnostics", initialfile="MFCPT_diagnostics.zip", defaultextension=".zip", filetypes=[("ZIP", "*.zip")], parent=self)
            if path:
                views = engine.snapshot()
                self.job(lambda: diagnostics_archive(engine.store, engine.root, path, views), lambda p: self.status.set(f"Saved diagnostics: {p}"))

        def settings(self):
            idx = self.current; cfg = replace(engine.configs[idx - 1])
            win = tk.Toplevel(self); win.title(f"CH{idx} settings"); win.geometry("760x730"); win.minsize(590, 450)
            notebook = ttk.Notebook(win); notebook.pack(fill="both", expand=True, padx=12, pady=12)
            inventory = serial_ports(); ports = [p["port"] for p in inventory]
            variables = {}
            pages = [
                ("Devices", [("enabled", "Enable channel"), ("name", "Channel name"), ("cpt_port", "CPT port"), ("nex_port", "NEX port"),
                    ("mfc_channel", "MFC channel (1–8)"), ("flow_unit", "Flow unit from instrument"), ("flow_max", "Full-scale flow"),
                    ("setup_tag", "Gas / plumbing / pump setup ID"), ("high_pressure_limit", "Pressure trip limit (mbar)"),
                    ("stale_seconds", "Pressure timeout (s)"), ("poll_interval", "Flow read interval (s)"), ("slew_per_second", "Maximum output ramp (flow unit/s)"),
                    ("flow_response_timeout", "Flow tracking timeout (s)")]),
                ("Control / Scan", [("kp", "PI Kp multiplier"), ("ki", "PI Ki multiplier"), ("deadband", "Deadband (mbar)"),
                    ("filter_tau", "Pressure filter time constant (s)"), ("trim_limit", "Maximum PI trim (flow unit)"),
                    ("lock_error", "Freeze band ± (mbar; chart shading)"), ("release_error", "Release error (mbar)"),
                    ("flow_tolerance", "Allowed flow tracking error"), ("zero_tolerance", "Zero-flow tolerance"),
                    ("scan_min_flow", "Scan minimum flow"), ("scan_step", "Scan flow step"), ("scan_max_flow", "Scan maximum flow"), ("scan_max_pressure", "Scan maximum pressure"),
                    ("scan_dwell", "Minimum dwell (s)"), ("scan_timeout", "Point timeout (s)"),
                    ("scan_window", "Stability observation window (s)"), ("scan_hold", "Stable hold duration (s)"),
                    ("scan_std", "Maximum scan standard deviation (mbar)"), ("scan_slope", "Maximum scan drift (mbar/s)"),
                    ("scan_mean_delta", "Maximum scan mean change (mbar)")]),
                ("Protocol / Calibration", [("nex_baud", "NEX baud"), ("terminator", "NEX terminator CR / CRLF"),
                    ("serial_timeout", "NEX response timeout (s)"), ("ack_pattern", "Full-match success response regex"),
                    ("flow_pattern", "Optional flow regex, named value group"), ("cpt_a", "CPT count scale A"), ("cpt_b", "CPT offset B"),
                    ("pressure_reference", "CPT pressure reference (mbar)"), ("pressure_min", "Valid minimum pressure"),
                    ("pressure_max", "Valid maximum pressure"), ("pressure_label", "Pressure basis / calibration description")])]
            if hasattr(cfg, "cpt_zero_status_is_measurement"):
                pages[-1][1].append(("cpt_zero_status_is_measurement", "Verified zero-status frame is a measurement"))
            for title, fields in pages:
                shell = ttk.Frame(notebook); notebook.add(shell, text=title)
                canvas = tk.Canvas(shell, bg="#edf1f5", highlightthickness=0)
                scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
                scrollbar.pack(side="right", fill="y"); canvas.pack(side="left", fill="both", expand=True)
                canvas.configure(yscrollcommand=scrollbar.set)
                page = ttk.Frame(canvas, padding=12); page.columnconfigure(1, weight=1)
                page_window = canvas.create_window((0, 0), window=page, anchor="nw")
                page.bind("<Configure>", lambda e, c=canvas: c.configure(scrollregion=c.bbox("all")))
                canvas.bind("<Configure>", lambda e, c=canvas, w=page_window: c.itemconfigure(w, width=e.width))
                for row, (key, label) in enumerate(fields):
                    ttk.Label(page, text=label, wraplength=270).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=6)
                    if isinstance(getattr(cfg, key), bool):
                        var = tk.BooleanVar(value=getattr(cfg, key)); ttk.Checkbutton(page, variable=var).grid(row=row, column=1, sticky="w")
                    else:
                        var = tk.StringVar(value=str(getattr(cfg, key)))
                        if key in ("cpt_port", "nex_port"):
                            ttk.Combobox(page, textvariable=var, values=ports, width=38).grid(row=row, column=1, sticky="ew")
                        else: ttk.Entry(page, textvariable=var, width=38).grid(row=row, column=1, sticky="ew")
                    variables[key] = var
                if title == "Protocol / Calibration":
                    ttk.Label(page, text="CPT conversion is inherited from v1.4; checksum and pressure basis need hardware verification.\n"
                        "NEX default: numeric RF response and OK for SS/SF, per manufacturer manual.\n"
                        "Unknown replies stop output. Change patterns only for a verified firmware variant.\n"
                        "Enable a zero-status frame only after confirming its meaning with the physical gauge.",
                        wraplength=520, foreground="#785a2c").grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=12)
                if title == "Devices":
                    text = "\n".join(f"{p['port']} | {p['description']} | USB serial {p['serial'] or '(none)'}" for p in inventory)
                    ttk.Label(page, text=text or "No serial adapters detected (DEMO does not require adapters).", wraplength=520, foreground="#687789").grid(row=len(fields), column=0, columnspan=2, sticky="w", pady=12)
                # Per-widget binding keeps wheel scrolling inside this settings tab.
                def wheel(event, c=canvas):
                    if event.delta: c.yview_scroll(-1 if event.delta > 0 else 1, "units")
                canvas.bind("<MouseWheel>", wheel)
                for child in page.winfo_children(): child.bind("<MouseWheel>", wheel)
            def save():
                try:
                    values = asdict(cfg)
                    for key, var in variables.items():
                        old = values[key]
                        if isinstance(old, bool): values[key] = bool(var.get())
                        elif isinstance(old, int):
                            v = number(var.get(), name=key)
                            if int(v) != v: raise ValidationError(f"{key} must be an integer")
                            values[key] = int(v)
                        elif isinstance(old, float): values[key] = number(var.get(), name=key)
                        else: values[key] = var.get().strip()
                    for kind in ("cpt", "nex"):
                        if values[f"{kind}_port"] != getattr(cfg, f"{kind}_port"):
                            values[f"{kind}_serial"] = ""; values[f"{kind}_location"] = ""
                        matches = [p for p in inventory if p["port"].upper() == values[f"{kind}_port"].upper()]
                        if len(matches) == 1:
                            values[f"{kind}_serial"] = matches[0]["serial"]; values[f"{kind}_location"] = matches[0]["location"]
                    updated = ChannelConfig(**values).validate()
                    self.send("config", idx, config=updated, on_success=win.destroy)
                except Exception as e: messagebox.showerror("Invalid setting", str(e), parent=win)
            ttk.Label(win, text="Device changes require Disconnect. Apply operational target/flow from the main screen.", padding=6).pack(fill="x")
            ttk.Button(win, text="Save settings", command=save).pack(pady=(0, 12))

        def open_history(self):
            path = filedialog.askopenfilename(title="Open current or previous recording", initialdir=engine.root / "sessions",
                filetypes=[("SQLite database", "*.sqlite *.db"), ("All files", "*")], parent=self)
            if not path: return
            self.job(lambda: history_info(path), lambda info: HistoryWindow(self, path, info))

        def poll(self):
            for item in self.pending[:]:
                future, success = item
                if future.done():
                    self.pending.remove(item)
                    try:
                        future.result()
                        if success: success()
                    except Exception as e:
                        self.status.set(str(e)); self.status_until = time.monotonic() + 8
                        if not self.closing: messagebox.showerror("Operation not completed", str(e), parent=self)
            for item in self.jobs[:]:
                future, success = item
                if future.done():
                    self.jobs.remove(item)
                    try:
                        success(future.result()); self.status_until = time.monotonic() + 6
                    except Exception as e:
                        self.status.set(str(e)); self.status_until = time.monotonic() + 8
                        if not self.closing: messagebox.showerror("File operation failed", str(e), parent=self)
            views = engine.snapshot()
            for idx, view in views.items():
                title, labels, state, age, card = self.cards[idx]
                title.configure(text=f"{view['name']}  ·  {view['flow_unit']}")
                for label, key in zip(labels, ("pressure", "flow_actual", "flow_acknowledged")):
                    digits = display_number(view[key])
                    available = max(55, (card.winfo_width() - 32) / 3 - 8)
                    size = max(11, min(23, int(23 * available / max(1, self.digit_font.measure(digits)))))
                    label.configure(text=digits, font=("Consolas", size, "bold"))
                color = "#b23b31" if view["state"] in ("FAULT", "STOPPING") else "#087f71" if view["state"] in ("RUNNING", "SCANNING") else "#687789"
                state.configure(text=view["state"], fg=color)
                a = view["pressure_age"]
                stale = a is not None and view["pressure"] is None
                flow_stale = view["flow_age"] is not None and view["flow_actual"] is None
                pressure_age = (f"P stale {a:.1f} s · last {display_number(view['last_pressure'])} mbar" if stale
                                else f"P age {a:.2f} s" if a is not None else "P: no measurement")
                flow_age = (f"F stale {view['flow_age']:.1f} s" if flow_stale
                            else f"F age {view['flow_age']:.2f} s" if view["flow_age"] is not None else "F: no measurement")
                age.configure(text=f"{pressure_age}\n{flow_age} · ACK = accepted command, not measured flow",
                    wraplength=max(190, card.winfo_width() - 26), fg="#b23b31" if stale or flow_stale else "#687789")
                card.configure(highlightbackground="#17649a" if idx == self.current else "#ccd5df", highlightthickness=2 if idx == self.current else 1)
            view = views.get(self.current)
            if view:
                def fmt(v, unit=""): return display_number(v) + unit if v is not None else "—"
                maptext = f"{view['map_range'][0]:.2f} to {view['map_range'][1]:.2f} mbar" if view["map_range"] else "No validated map"
                self.detail.set(f"{view['message']}\n\nApplied: {view['mode']}\n"
                    f"Target {view['configured_target']:g} mbar · manual {view['manual']:g}\n"
                    f"Flow request: {fmt(view['flow_requested'])}\n"
                    f"Last sent: {fmt(view['flow_commanded'])}\n"
                    f"Accepted (ACK): {fmt(view['flow_acknowledged'])}\n"
                    f"Error: {fmt(view['pressure_error'], ' mbar')}\n"
                    f"Std (3 s): {fmt(view['pressure_std'], ' mbar')}\n"
                    f"Drift: {fmt(view['pressure_slope'], ' mbar/s')}\n"
                    f"AUTO: {view['auto_state']}\nMap: {maptext}")
                self.manual_label.configure(text=f"Manual flow ({view['flow_unit']})")
                if not self.closing and time.monotonic() >= self.status_until:
                    recording = f"RECORDING ERROR: {engine.store.error}" if engine.store.failed.is_set() else engine.store.directory.name
                    self.status.set(f"CH{self.current}: {view['cpt_status']} | Recording: {recording}")
            now = time.time()
            if now - self.last_plot >= .25 and view:
                end = self.paused_end or now; window = float(self.window.get().split()[0])
                rows = self.paused_rows[self.current] if self.paused_rows is not None else engine.plot_rows(self.current, end - window, end)
                self.chart.update(rows, end, window, view["flow_unit"], autoscale=self.auto_y.get(),
                    target_tolerance=engine.configs[self.current - 1].lock_error, pressure_label=view["pressure_label"])
                self.canvas.draw_idle(); self.last_plot = now
                self.graph_note.configure(text=(f"GRAPH PAUSED at {datetime.fromtimestamp(end).strftime('%H:%M:%S')} · digits above remain live."
                    if self.paused_end is not None else "Fixed time width · right edge = now. Graph pause keeps the digits live.") +
                    "  Shading: target ± freeze band; gaps: missing measurements.")
            events = engine.recent_events()
            new = [x for x in events if self.last_log is None or x[0] > self.last_log]
            if new:
                self.logtext.configure(state="normal")
                for wall, level, source, message in new:
                    self.logtext.insert("end", f"{datetime.fromtimestamp(wall).strftime('%H:%M:%S')} {level:7} {source} {message}\n")
                lines = int(self.logtext.index("end-1c").split(".")[0])
                if lines > 500: self.logtext.delete("1.0", f"{lines - 500}.0")
                self.logtext.see("end"); self.logtext.configure(state="disabled"); self.last_log = new[-1][0]
            if self.closing and engine.closed.is_set() and not self.jobs:
                self.pool.shutdown(wait=False)
                if engine.close_error: messagebox.showwarning("Shutdown status", engine.close_error, parent=self)
                self.destroy(); return
            self.after(100, self.poll)

        def on_close(self):
            if self.closing: return
            if messagebox.askokcancel("Exit", "Stop output, finish recording and exit?", parent=self):
                self.closing = True; self.status.set("Stopping output and finishing recording…")
                engine.request("shutdown")

    class HistoryWindow(tk.Toplevel):
        def __init__(self, parent, path, info):
            super().__init__(parent); self.parent = parent; self.path = path; self.info = info
            self.title("Recorded data — " + Path(path).name); self.geometry("1080x760"); self.minsize(850, 610)
            self.generation = 0; self.plotdata = None; self.range_start = None; self.range_end = None
            self.cursor_generation = 0; self.loading = False; self.load_after = None; self.adjusting_range = False
            if info["start"] is None or info["end"] is None:
                self.destroy(); raise ValidationError("Recording contains no data yet")
            controls = ttk.Frame(self, padding=10); controls.pack(fill="x")
            self.ch = tk.IntVar(value=info["channels"][0]); self.window = tk.StringVar(value="60")
            ttk.Label(controls, text="Channel").pack(side="left")
            channel_box = ttk.Combobox(controls, textvariable=self.ch, values=info["channels"], width=5, state="readonly")
            channel_box.pack(side="left", padx=6); channel_box.bind("<<ComboboxSelected>>", lambda e: self.load())
            ttk.Label(controls, text="Window (s / All)").pack(side="left")
            window_box = ttk.Combobox(controls, textvariable=self.window, values=("20", "60", "300", "900", "1800", "All"), width=8, state="readonly")
            window_box.pack(side="left", padx=6); window_box.bind("<<ComboboxSelected>>", lambda e: self.load())
            ttk.Button(controls, text="◀ Previous", command=lambda: self.move(-1)).pack(side="left", padx=3)
            ttk.Button(controls, text="Next ▶", command=lambda: self.move(1)).pack(side="left", padx=3)
            ttk.Button(controls, text="Export CSV + figures", command=self.export).pack(side="right")
            self.offset = tk.DoubleVar(value=max(0., info["end"] - info["start"] - 60))
            self.slider = ttk.Scale(self, from_=0, to=max(1, info["end"] - info["start"] - 60), variable=self.offset, orient="horizontal")
            self.slider.pack(fill="x", padx=12); self.offset.trace_add("write", self.slide)
            self.label = tk.StringVar(value="Slide to inspect a fixed-width range.")
            ttk.Label(self, textvariable=self.label, padding=(10, 6), wraplength=1000).pack(fill="x")
            self.readout = tk.StringVar(value="Click the graph for exact stored pressure / flow values. Display bins are used only for drawing.")
            ttk.Label(self, textvariable=self.readout, font=("Consolas", 11), padding=(10, 7),
                      wraplength=1000, foreground="#233346").pack(fill="x")
            self.chart = TrendFigure(figsize=(9, 5.5)); self.canvas = FigureCanvasTkAgg(self.chart.figure, master=self)
            self.canvas.get_tk_widget().pack(fill="both", expand=True)
            self.canvas.mpl_connect("button_press_event", self.inspect)
            ttk.Label(self, text="Selected range keeps its time width while scrolling. Choose All only for the full recording overview.",
                      foreground="#687789", padding=(10, 6), wraplength=1000).pack(fill="x")
            self.bind("<Alt-Left>", lambda e: self.move(-1)); self.bind("<Alt-Right>", lambda e: self.move(1))
            self.load()

        def slide(self, *_):
            if self.adjusting_range: return
            if self.load_after is not None: self.after_cancel(self.load_after)
            self.load_after = self.after(220, self.load)

        def move(self, direction):
            if self.window.get() == "All": return
            _, _, maximum = history_view_range(self.info["start"], self.info["end"], self.offset.get(), self.window.get())
            self.adjusting_range = True
            try: self.offset.set(clamp(self.offset.get() + direction * float(self.window.get()), 0., maximum))
            finally: self.adjusting_range = False
            self.load()

        def load(self):
            if self.load_after is not None:
                self.after_cancel(self.load_after); self.load_after = None
            self.generation += 1; generation = self.generation
            self.cursor_generation += 1; self.loading = True
            start, end, maximum = history_view_range(self.info["start"], self.info["end"], self.offset.get(), self.window.get())
            self.adjusting_range = True
            try:
                self.slider.configure(to=max(1., maximum), state="normal" if maximum > 0 else "disabled")
                self.offset.set(start - self.info["start"])
            finally: self.adjusting_range = False
            idx = self.ch.get(); self.chart.set_cursor()
            self.label.set("Loading…")
            self.readout.set("Click the graph for exact stored values in the selected range.")
            def done(data):
                if not self.winfo_exists() or generation != self.generation: return
                self.loading = False
                self.plotdata = data; self.range_start = start; self.range_end = end; self.loaded_ch = idx
                cfg = range_config(data["info"]["metadata"], idx, start, end)
                self.chart.reset_limits(); self.chart.update(data["control"], end, end - start, cfg.get("flow_unit", "device unit"), live=False,
                    pressure_rows=data["pressure"], target_tolerance=cfg.get("lock_error", 0.), pressure_label=cfg.get("pressure_label", "Pressure"))
                self.canvas.draw_idle()
                self.label.set(f"{datetime.fromtimestamp(start).isoformat(timespec='seconds')}  to  {datetime.fromtimestamp(end).isoformat(timespec='seconds')}\n"
                    f"CH{idx} · fixed width {end - start:g} s · display bin {data['bin_seconds']:.3g} s. "
                    "Blue shading = pressure min/max; orange = target freeze band. CSV keeps original samples.")
            self.parent.job(lambda: history_plot(self.path, idx, start, end), done)

        def inspect(self, event):
            if self.loading or self.plotdata is None or event.inaxes not in self.chart.axes or event.xdata is None or event.button != 1: return
            x = clamp(event.xdata, 0., self.range_end - self.range_start); wall = self.range_start + x
            self.chart.set_cursor(x); self.canvas.draw_idle()
            self.cursor_generation += 1; cursor_generation = self.cursor_generation; generation = self.generation
            start, end, idx = self.range_start, self.range_end, self.loaded_ch
            self.readout.set("Reading exact stored samples…")
            def done(data):
                if not self.winfo_exists() or generation != self.generation or cursor_generation != self.cursor_generation: return
                stamp = datetime.fromtimestamp(wall).strftime("%H:%M:%S.%f")[:-3]
                def sampled(key):
                    t = data[key]
                    return "missing" if t is None else datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]
                self.readout.set(f"Cursor {stamp} | P {display_number(data['pressure'])} mbar | "
                    f"Flow {display_number(data['flow_actual'])} {data['flow_unit']} | ACK {display_number(data['flow_acknowledged'])}\n"
                    f"Exact sample times: pressure {sampled('pressure_wall')} · control {sampled('control_wall')} | "
                    f"request {display_number(data['flow_requested'])} · sent {display_number(data['flow_commanded'])}")
            self.parent.job(lambda: history_inspect(self.path, idx, wall, start, end), done)

        def export(self):
            if self.plotdata is None: return
            directory = filedialog.askdirectory(title="Export selected range", parent=self)
            if directory:
                start, end, idx = self.range_start, self.range_end, self.loaded_ch
                self.parent.job(lambda: export_recording(self.path, directory, idx, start, end),
                                lambda paths: self.parent.status.set(f"Exported {len(paths)} files to {directory}"))

    app = App()
    try: app.mainloop()
    finally:
        if not engine.closed.is_set(): engine.shutdown()


def run_demo_headless(engine, seconds, destination):
    idx = next(c.index for c in engine.configs if c.enabled)
    engine.request("connect", idx).result(3)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if engine.snapshot().get(idx, {}).get("state") == "IDLE": break
        time.sleep(.05)
    else: raise ControlError("Demo did not become ready")
    engine.request("apply", idx, mode="MANUAL", target=40, manual=180).result(2)
    engine.request("start", idx).result(2)
    start = time.time()
    try:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline: time.sleep(.1)
    finally:
        engine.shutdown()
    end = time.time()
    export_recording(engine.store.db_path, destination, idx, start, end)
    print(json.dumps({"session": str(engine.store.db_path), "exports": str(destination), "shutdown_error": engine.close_error}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="Use simulated equipment, never real serial ports")
    parser.add_argument("--demo-headless", action="store_true", help="Exercise simulation and export without a display")
    parser.add_argument("--seconds", type=float, default=12)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    demo = args.demo or args.demo_headless
    root = args.data_dir or user_data_dir() / ("demo" if demo else "laboratory")
    root.mkdir(parents=True, exist_ok=True)
    lock = None; engine = None
    try:
        # Real instances cannot evade the global lock by selecting another data directory.
        lock = InstanceLock(user_data_dir() / ("demo.lock" if demo else "laboratory.lock"))
        configs = load_configs(root / "settings.json")
        if demo and not (root / "settings.json").exists():
            configs = [replace(c, enabled=True, cpt_port=f"DEMO-CPT{c.index}", nex_port="DEMO-NEX", flow_unit="sim. unit") for c in configs]
        save_configs(root / "settings.json", configs)
        engine = Engine(configs, root, demo)
        if args.demo_headless:
            number(args.seconds, .5, 3600, "Demo duration")
            run_demo_headless(engine, args.seconds, args.output or root / "exports")
        else: run_gui(engine)
        return 0
    except Exception as e:
        detail = f"MFCPT startup/runtime error: {e}"
        print(detail, file=sys.stderr)
        try:
            (root / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
            if not args.demo_headless:
                import tkinter as tk
                from tkinter import messagebox
                r = tk.Tk(); r.withdraw(); messagebox.showerror("MFCPT", detail); r.destroy()
        except Exception: pass
        return 1
    finally:
        if engine and not engine.closed.is_set():
            try: engine.shutdown()
            except Exception as e: print(f"Shutdown error: {e}", file=sys.stderr)
        if lock: lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
