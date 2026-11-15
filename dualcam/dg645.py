"""DG645 single-event controller, with no automatic trigger retries.

SRS DG645 User Manual revision 1.1, pp. 27, 49-57, 60-61:
https://www.thinksrs.com/downloads/pdfs/manuals/DG645m.pdf

One event produces the outputs selected by the wiring profile. The two-valve
profile uses AB/CD for valves and EF/GH for camera AcquisitionStart. Camera
frame rate is deliberately absent here. T1 is instrument-derived; it is read
and checked against the current cycle, never assigned or compared to an old T1.
Output voltage settings are specified INTO 50 ohms, not open-circuit voltages.
"""
from __future__ import annotations

from collections import deque
from copy import deepcopy
import math
import socket
import threading
import time


class DG645Error(RuntimeError):
    pass


class DG645CommunicationError(DG645Error):
    """The connection is unusable. A failed trigger must never be retried."""


class DG645TriggerUncertain(DG645CommunicationError):
    """The single trigger may already have reached the instrument."""


DEFAULT_TIMING = {
    "camera_delay_ms": 0.0,
    "valve_delay_ms": 50.0,
    "valve_width_ms": 100.0,
    "camera_width_us": 20.0,
    "camera_amplitude_v": 5.0,
    "valve_amplitude_v": 5.0,
    "camera_offset_v": 0.0,
    "valve_offset_v": 0.0,
}
CHANNELS = {"T0": 0, "T1": 1, **{ch: i + 2 for i, ch in enumerate("ABCDEFGH")}}
OUTPUTS = {"T0": 0, "AB": 1, "CD": 2, "EF": 3, "GH": 4}
MODE_VALUES = {"TSRC": 5, "BURM": 0, "ADVT": 0, "INHB": 0}
ERROR_BITS = 0x3C

WIRING_PROFILES = {
    "legacy": {"AB": "valve", "CD": "camera", "EF": "camera"},
    "dual_valve": {"AB": "valve", "CD": "valve2", "EF": "camera", "GH": "camera"},
}


def output_roles(timing):
    profile = timing.get("wiring_profile", "legacy")
    if profile not in WIRING_PROFILES:
        raise DG645Error(f"Unknown DG wiring profile: {profile!r}")
    return dict(WIRING_PROFILES[profile])


def _number(value, name, lower=None, upper=None):
    try:
        value = float(value)
    except (TypeError, ValueError) as exc:
        raise DG645Error(f"Invalid {name}: {value!r}") from exc
    if not math.isfinite(value) or (lower is not None and value < lower) or (
        upper is not None and value > upper
    ):
        raise DG645Error(f"Invalid {name}: {value!r}; range {lower} to {upper}")
    return value


def validate_timing(timing):
    outputs = output_roles(timing)
    values = {**DEFAULT_TIMING, **timing}
    values = {k: _number(values[k], k) for k in DEFAULT_TIMING}
    values["wiring_profile"] = timing.get("wiring_profile", "legacy")
    if "valve2" in outputs.values():
        for suffix in ("delay_ms", "width_ms", "amplitude_v", "offset_v"):
            key = "valve2_" + suffix
            values[key] = _number(timing.get(key, values["valve_" + suffix]), key)
        _number(values["valve2_delay_ms"], "valve2 delay", 0, 1999999)
        _number(values["valve2_width_ms"], "valve2 width", .000001, 1999999)
    for name in ("camera_delay_ms", "valve_delay_ms"):
        _number(values[name], name, 0, 1999999)
    _number(values["valve_width_ms"], "valve_width_ms", 0.000001, 1999999)
    _number(values["camera_width_us"], "camera_width_us", 6, 1e9)
    for prefix in set(outputs.values()):
        amp = _number(values[prefix + "_amplitude_v"], prefix + " amplitude", .5, 5)
        off = _number(values[prefix + "_offset_v"], prefix + " offset", -2, 2)
        if max(abs(off), abs(off + amp)) > 6:
            raise DG645Error("DG645 absolute output level must not exceed 6 V")
    delays = dict.fromkeys("ABCDEFGH", 0.0)
    for pair, prefix in outputs.items():
        start = values[prefix + "_delay_ms"] / 1000
        width = (values["camera_width_us"] / 1e6 if prefix == "camera"
                 else values[prefix + "_width_ms"] / 1000)
        delays[pair[0]], delays[pair[1]] = start, start + width
    if max(delays.values()) >= 2000 - 25e-9:
        raise DG645Error("DG645 last edge must be below 2000 s")
    return values, delays

class DG645:
    """Serialized TCP client. Connect identifies only; configure never triggers.

    configure() authorizes one fire_once(). Calling fire_once() again requires
    another successful configure(). An ambiguous TCP result is always terminal
    for that event: no reconnect, resend, or substitute hardware trigger.
    """

    def __init__(self, host, port=5024, timeout=3):
        self.host = str(host).strip()
        self.port = int(port)
        self.timeout = _number(timeout, "socket timeout", 0.01, 60)
        self.sock = None
        self.identity = ""
        self.trace = deque(maxlen=2000)
        self.diagnostics = []
        self.last_trigger = None
        self.last_snapshot = None
        self._lock = threading.RLock()
        self._expected = None
        self._armed_once = False
        self._earliest_idle = 0.0
        self._reset_stream()

    @property
    def connected(self):
        return self.sock is not None

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *args):
        self.close()

    def _reset_stream(self):
        self._buffer = bytearray()
        self._after_cr = False
        self._telnet_state = "data"
        self._telnet_verb = None
        self._negotiated = set()
        self._echoes = deque(maxlen=128)

    def close(self):
        """Close communications. This does NOT cancel a running hardware pulse."""
        with self._lock:
            sock, self.sock = self.sock, None
            self._armed_once = False
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                sock.close()
            self._reset_stream()

    def connect(self):
        with self._lock:
            self.close()
            if not self.host or not 1 <= self.port <= 65535:
                raise DG645Error("Enter the DG645 host and a valid TCP port")
            try:
                self.sock = socket.create_connection((self.host, self.port), self.timeout)
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.identity = self._query("*IDN?")
                fields = self.identity.split(",")
                if len(fields) < 2 or fields[1].strip().upper() != "DG645":
                    raise DG645Error(f"Not a DG645: {self.identity!r}")
                status = self._status()
                if self._has_error(status):
                    self.diagnostics.append({"context": "pre_existing_on_connect", **status})
                return self.identity
            except Exception:
                self.close()
                raise

    def _send_bytes(self, payload):
        if self.sock is None:
            raise DG645CommunicationError("DG645 disconnected; explicitly reconnect")
        try:
            self.sock.settimeout(self.timeout)
            self.sock.sendall(payload)
        except OSError as exc:
            self.close()
            raise DG645CommunicationError(f"DG645 send failed: {exc}") from exc

    @staticmethod
    def _normalize(command):
        return "".join(command.upper().split())

    def _write(self, command):
        if not command or any(c in command for c in "\r\n;"):
            raise DG645Error("One ASCII command per transaction required")
        self._echoes.append(self._normalize(command))
        self._send_bytes((command + "\r\n").encode("ascii"))
        self.trace.append("> " + command)

    def _telnet_option(self, verb, option):
        if verb in (252, 254):
            self._negotiated = {x for x in self._negotiated if x[1] != option}
            return
        if verb == 251:  # WILL: allow echo and suppress-go-ahead.
            reply = 253 if option in (1, 3) else 254
        elif verb == 253:  # DO: never echo the server's replies.
            reply = 251 if option == 3 else 252
        else:
            return
        key = (verb, option, reply)
        if key not in self._negotiated:
            self._negotiated.add(key)
            self._send_bytes(bytes((255, reply, option)))

    def _feed(self, data):
        for byte in data:
            state = self._telnet_state
            if state == "data":
                if byte == 255:
                    self._telnet_state = "iac"
                else:
                    self._buffer.append(byte)
            elif state == "iac":
                if byte == 255:
                    self._buffer.append(byte)
                    self._telnet_state = "data"
                elif byte in (251, 252, 253, 254):
                    self._telnet_verb = byte
                    self._telnet_state = "option"
                elif byte == 250:
                    self._telnet_state = "subnegotiation"
                else:
                    self._telnet_state = "data"
            elif state == "option":
                self._telnet_option(self._telnet_verb, byte)
                self._telnet_state = "data"
            elif state == "subnegotiation":
                if byte == 255:
                    self._telnet_state = "subnegotiation_iac"
            elif state == "subnegotiation_iac":
                self._telnet_state = "data" if byte == 240 else "subnegotiation"
        if len(self._buffer) > 65536:
            self.close()
            raise DG645CommunicationError("DG645 response exceeds 64 KiB")

    def _line(self):
        if self._after_cr and self._buffer:
            if self._buffer[0] in (0, 10):
                del self._buffer[0]
            self._after_cr = False
        for i, byte in enumerate(self._buffer):
            if byte in (10, 13):
                data = bytes(self._buffer[:i])
                del self._buffer[:i + 1]
                self._after_cr = byte == 13
                try:
                    return data.decode("ascii").strip()
                except UnicodeDecodeError as exc:
                    self.close()
                    raise DG645CommunicationError("Non-ASCII DG645 reply") from exc
        return None

    def _query(self, command):
        self._write(command)
        deadline = time.monotonic() + self.timeout
        total = 0
        while True:
            line = self._line()
            if line is not None:
                # Setter echoes can precede a later query response. Ignore all
                # known sent commands, not only the most recent query's echo.
                if not line or line in (">", ">>"):
                    continue
                if line.lower().startswith("dg645 telnet session:"):
                    line = line[len("dg645 telnet session:"):].strip()
                    if not line:
                        continue
                line = line.lstrip("> ")
                normalized = self._normalize(line)
                if normalized in self._echoes:
                    self._echoes.remove(normalized)
                    continue
                self.trace.append("< " + line)
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.close()
                raise DG645CommunicationError(f"DG645 timeout for {command}; no retry")
            try:
                if self.sock is None:
                    raise DG645CommunicationError("DG645 disconnected")
                self.sock.settimeout(remaining)
                data = self.sock.recv(4096)
                if not data:
                    raise DG645CommunicationError("DG645 closed the connection")
                total += len(data)
                if total > 131072:
                    raise DG645CommunicationError("Excessive Telnet reply")
                self._feed(data)
            except (OSError, DG645CommunicationError) as exc:
                self.close()
                raise DG645CommunicationError(f"DG645 query {command} failed: {exc}") from exc

    def _float_query(self, command, lower=None, upper=None):
        try:
            return _number(self._query(command), command, lower, upper)
        except DG645Error:
            self.close()
            raise

    def _int_query(self, command, lower=0, upper=255):
        value = self._float_query(command, lower, upper)
        if int(value) != value:
            self.close()
            raise DG645CommunicationError(f"Non-integer {command} response: {value}")
        return int(value)

    def _opc(self):
        if self._int_query("*OPC?", 1, 1) != 1:
            raise DG645Error("DG645 command completion not confirmed")

    def _status(self):
        result = {"esr": self._int_query("*ESR?"), "errors": []}
        for _ in range(21):
            error = self._int_query("LERR?")
            if error == 0:
                return result
            result["errors"].append(error)
        raise DG645Error("DG645 error queue did not empty")

    @staticmethod
    def _has_error(status):
        return bool(status["esr"] & ERROR_BITS or status["errors"])

    def _checked(self, command):
        self._write(command)
        self._opc()
        status = self._status()
        if self._has_error(status):
            self.diagnostics.append({"context": command, **status})
            raise DG645Error(f"DG645 rejected {command}: {status}; no trigger sent")

    def _delay(self, channel):
        reply = self._query(f"DLAY? {CHANNELS[channel]}")
        try:
            ref, delay = reply.split(",")
            reference = int(ref)
            if reference not in CHANNELS.values():
                raise ValueError("unknown reference")
            return {"reference": next(k for k, v in CHANNELS.items() if v == reference),
                    "delay_s": _number(delay, f"{channel} delay")}
        except (ValueError, DG645Error) as exc:
            self.close()
            raise DG645CommunicationError(f"Invalid {channel} delay response: {reply!r}") from exc

    def snapshot(self):
        with self._lock:
            result = {
                "identity": self.identity,
                "modes": {k: self._int_query(k + "?", 0, 6) for k in MODE_VALUES},
                "holdoff_s": self._float_query("HOLD?", 0, 2000),
                "delays": {ch: self._delay(ch) for ch in "ABCDEFGH"},
                "t1": self._delay("T1"),
                "outputs": {},
            }
            for name, idx in OUTPUTS.items():
                result["outputs"][name] = {
                    "amplitude_v": self._float_query(f"LAMP? {idx}", 0.5, 5),
                    "offset_v": self._float_query(f"LOFF? {idx}", -2, 2),
                    "polarity": self._int_query(f"LPOL? {idx}", 0, 1),
                }
            absolute = {"T0": 0.0}
            def resolve(ch, trail=()):
                if ch in absolute:
                    return absolute[ch]
                if ch in trail:
                    raise DG645Error(f"DG645 delay reference cycle: {trail} -> {ch}")
                item = result["t1"] if ch == "T1" else result["delays"][ch]
                absolute[ch] = resolve(item["reference"], (*trail, ch)) + item["delay_s"]
                if not 0 <= absolute[ch] <= 2000:
                    raise DG645Error(f"DG645 {ch} absolute delay out of range")
                return absolute[ch]
            for ch in (*"ABCDEFGH", "T1"):
                resolve(ch)
            result["absolute_delays_s"] = absolute
            result["cycle_duration_s"] = absolute["T1"]
            status = self._status()
            if self._has_error(status):
                raise DG645Error(f"DG645 snapshot reported errors: {status}")
            result["diagnostics"] = deepcopy(self.diagnostics)
            self.last_snapshot = deepcopy(result)
            return result

    @staticmethod
    def _validate_timing(timing):
        return validate_timing(timing)

    def configure(self, timing):
        """Set/read back timing without a trigger. All A-H are referenced to T0.

        Legacy: AB valve, CD/EF cameras, GH disconnected.
        dual_valve: AB Valve1, CD Valve2, EF Manta1, GH Manta2.
        T0 is not an intended connected experiment output.
        """
        values, delays = self._validate_timing(timing)
        with self._lock:
            self._armed_once = False
            if self._int_query("*STB?") & 0x06:
                raise DG645Error("DG645 is busy; wait for the previous pulse to finish")
            old = self._status()
            if self._has_error(old):
                self.diagnostics.append({"context": "pre_existing_before_configure", **old})
            # First switch away from an autonomous internal/line trigger source.
            for command in ("TSRC 5", "BURM 0", "ADVT 0", "INHB 0", "HOLD 0"):
                self._checked(command)
            for ch, delay in delays.items():
                self._checked(f"DLAY {CHANNELS[ch]},0,{delay:.12f}")
            expected_outputs = {}
            outputs = output_roles(values)
            for name, prefix in outputs.items():
                idx = OUTPUTS[name]
                amp, off = values[prefix + "_amplitude_v"], values[prefix + "_offset_v"]
                for command in (f"LOFF {idx},0", f"LAMP {idx},{amp:.6f}",
                                f"LOFF {idx},{off:.6f}", f"LPOL {idx},1"):
                    self._checked(command)
                expected_outputs[name] = dict(amplitude_v=amp, offset_v=off, polarity=1)
            if "GH" not in outputs:
                # Only the legacy profile leaves GH disconnected.
                for command in ("LOFF 4,0", "LAMP 4,0.5", "LPOL 4,1"):
                    self._checked(command)
                expected_outputs["GH"] = dict(amplitude_v=.5, offset_v=0., polarity=1)
            self._expected = dict(delays=delays, outputs=expected_outputs, timing=values)
            actual = self.snapshot()
            self._verify(actual)
            self._armed_once = True
            return actual

    def _verify(self, actual):
        if self._expected is None:
            raise DG645Error("Configure the DG645 before triggering")
        for name, target in MODE_VALUES.items():
            if actual["modes"][name] != target:
                raise DG645Error(f"DG645 {name} mismatch; no trigger sent")
        if not math.isclose(actual["holdoff_s"], 0, abs_tol=5e-12):
            raise DG645Error("DG645 holdoff mismatch; no trigger sent")
        for ch, target in self._expected["delays"].items():
            item = actual["delays"][ch]
            if item["reference"] != "T0" or not math.isclose(
                item["delay_s"], target, rel_tol=1e-13, abs_tol=5e-12
            ):
                raise DG645Error(f"DG645 {ch} delay mismatch: {item}; no trigger sent")
        for name, target in self._expected["outputs"].items():
            for field, value in target.items():
                tolerance = 0 if field == "polarity" else 0.0051
                if not math.isclose(actual["outputs"][name][field], value,
                                    rel_tol=0, abs_tol=tolerance):
                    raise DG645Error(f"DG645 {name}.{field} mismatch; no trigger sent")
        # T1 changes legitimately whenever the last programmed edge changes.
        expected_end = max(self._expected["delays"].values()) + 25e-9
        if not math.isclose(actual["cycle_duration_s"], expected_end,
                            rel_tol=1e-12, abs_tol=1e-9):
            raise DG645Error("DG645 derived T1 does not match this cycle; no trigger sent")

    def fire_once(self, before_trigger=None):
        """Send exactly one master trigger after fresh readback verification."""
        with self._lock:
            if not self._armed_once:
                raise DG645Error("No unused configured event; configure before triggering")
            self._armed_once = False
            actual = self.snapshot()
            self._verify(actual)
            if self._int_query("*STB?") & 0x06:
                raise DG645Error("DG645 is busy; no trigger sent")
            prior = self._int_query("INSR?")
            if prior:
                self.diagnostics.append({"context": "pre_existing_instrument_status", "insr": prior})
            # Recheck cancellation/camera health AFTER the potentially lengthy
            # instrument readback, immediately before the irreversible write.
            if before_trigger is not None:
                before_trigger()
            result = dict(sent_monotonic=time.monotonic(), sent_unix_ns=time.time_ns(),
                          status="attempting", trigger_count=1)
            self.last_trigger = result
            self._earliest_idle = time.monotonic() + actual["cycle_duration_s"]
            try:
                self._write("*TRG")  # NEVER retry this command, including on timeout.
                self._opc()
                result["acknowledged_monotonic"] = time.monotonic()
                self._earliest_idle = time.monotonic() + actual["cycle_duration_s"]
                status = self._status()
                result.update(status="sent", command_status=status)
                if self._has_error(status):
                    result["status"] = "uncertain"
                    raise DG645TriggerUncertain(f"DG645 trigger returned error status {status}")
                return deepcopy(result)
            except Exception as exc:
                result["status"] = "uncertain"
                result["error"] = str(exc)
                self.close()
                raise DG645TriggerUncertain(
                    "DG645 trigger delivery/result is uncertain; it may already have fired. "
                    "No trigger was retried. Wait for the scheduled valve pulse to finish. " + str(exc)
                ) from exc

    def wait_idle(self, timeout, stop_event=None):
        """Wait for completion; stop_event never cancels an already sent pulse.

        A Stop request only stops camera collection. No timing writes are sent
        here: changing a DG delay during a cycle could truncate the valve pulse.
        Completion is confirmed using BUSY/BURST and END_OF_DELAY, not *OPC?.
        """
        deadline = time.monotonic() + _number(timeout, "idle timeout", .01, 86400)
        events = 0
        stopped = False
        while True:
            stopped |= bool(stop_event is not None and stop_event.is_set())
            with self._lock:
                busy = self._int_query("*STB?") & 0x06
                events |= self._int_query("INSR?")
            if events & 0xF2:  # RATE, INHIBIT, ABORT_DELAY, PLL/Rb unlock.
                raise DG645Error(f"DG645 instrument event error after trigger: INSR={events}")
            if not busy and time.monotonic() >= self._earliest_idle:
                if self.last_trigger is not None and not events & 4:
                    raise DG645Error("DG645 idle but END_OF_DELAY was not observed")
                result = dict(idle=True, insr=events, stop_requested=stopped)
                if self.last_trigger is not None:
                    self.last_trigger.update(completion=result)
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DG645Error("DG645 cycle completion timed out; hardware pulse was not cancelled")
            time.sleep(min(.025, remaining))
