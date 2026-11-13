"""Mock TCP byte stream only. No network connections or equipment are used."""
from collections import deque
from contextlib import contextmanager
import socket
import threading
import time

import unittest
from unittest.mock import patch

from dualcam.dg645 import DG645, DG645Error, DG645TriggerUncertain


class Instrument:
    def __init__(self):
        self.commands = []
        self.modes = {"TSRC": 0, "BURM": 1, "ADVT": 1, "INHB": 3}
        self.delays = {i: (0, 9.0 if i in (8, 9) else .001) for i in range(2, 10)}
        self.outputs = {i: dict(LAMP=4.0, LOFF=0.0, LPOL=1) for i in range(5)}
        self.holdoff = 1.0
        self.errors = deque()
        self.esr = 0
        self.insr = 0
        self.busy_until = 0.0
        self.shots = 0
        self.reject = None
        self.override = {}
        self.disconnect_after_trigger = False

    def command(self, cmd):
        self.commands.append(cmd)
        if self.disconnect_after_trigger and self.shots and cmd == "*OPC?":
            return "DISCONNECT"
        if cmd in self.override:
            return self.override[cmd]
        if cmd == self.reject:
            self.errors.append(10)
            self.esr |= 32
            return None
        if cmd == "*IDN?":
            return "Stanford Research Systems,DG645,s/nOFFLINE,ver1.19.118"
        if cmd == "*OPC?":
            return "1"
        if cmd == "*ESR?":
            result, self.esr = self.esr, 0
            return str(result)
        if cmd == "LERR?":
            return str(self.errors.popleft() if self.errors else 0)
        if self.busy_until and time.monotonic() >= self.busy_until:
            self.busy_until = 0
            self.insr |= 4
        if cmd == "*STB?":
            return str(2 if self.busy_until else 0)
        if cmd == "INSR?":
            result, self.insr = self.insr, 0
            return str(result)
        if cmd == "*TRG":
            self.shots += 1
            self.insr |= 1
            self.busy_until = time.monotonic() + max(d[1] for d in self.delays.values()) + 25e-9
            return None
        if cmd == "HOLD?":
            return f"{self.holdoff:+.12f}"
        if cmd.startswith("HOLD "):
            self.holdoff = float(cmd.split()[1])
            return None
        for name in self.modes:
            if cmd == name + "?":
                return str(self.modes[name])
            if cmd.startswith(name + " "):
                self.modes[name] = int(cmd.split()[1])
                return None
        if cmd.startswith("DLAY? "):
            index = int(cmd.split()[1])
            ref, delay = ((0, max(d[1] for d in self.delays.values()) + 25e-9)
                          if index == 1 else self.delays[index])
            return f"{ref},{delay:+.12f}"
        if cmd.startswith("DLAY "):
            index, ref, delay = cmd.split()[1].split(",")
            self.delays[int(index)] = int(ref), float(delay)
            return None
        for name in ("LAMP", "LOFF", "LPOL"):
            if cmd.startswith(name + "? "):
                return str(self.outputs[int(cmd.split()[1])][name])
            if cmd.startswith(name + " "):
                index, value = cmd.split()[1].split(",")
                self.outputs[int(index)][name] = float(value)
                return None
        raise AssertionError(f"Unknown simulated DG command {cmd}")


class FakeSocket:
    """Byte stream fixture with fragmented Telnet controls and echoed writes."""
    def __init__(self, instrument):
        self.instrument = instrument
        self.pending = deque((b"\xff", b"\xfb\x01\xff\xfd\x03",
                              b"DG645 Telnet Session:\r", b"\x00"))
        self.line = bytearray()
        self.state = 0
        self.closed = False

    def settimeout(self, value):
        pass

    def setsockopt(self, *args):
        pass

    def shutdown(self, *args):
        self.closed = True

    def close(self):
        self.closed = True

    def sendall(self, data):
        if self.closed:
            raise ConnectionResetError("Fixture connection closed")
        for byte in data:
            if self.state == 2:
                self.state = 0
                continue
            if self.state == 1:
                self.state = 2 if byte in (251, 252, 253, 254) else 0
                continue
            if byte == 255:
                self.state = 1
                continue
            if byte in (10, 13):
                if not self.line:
                    continue
                cmd = self.line.decode("ascii")
                self.line.clear()
                reply = self.instrument.command(cmd)
                if reply == "DISCONNECT":
                    self.closed = True
                    return
                output = cmd.encode("ascii") + b"\r\n"
                if reply is not None:
                    output += str(reply).encode("ascii") + b"\r\x00"
                self.pending.extend((output[:2], output[2:]))
            else:
                self.line.append(byte)

    def recv(self, count):
        if self.closed:
            return b""
        if not self.pending:
            raise socket.timeout("Fixture has no reply")
        return self.pending.popleft()


@contextmanager
def simulator():
    instrument = Instrument()
    mock_socket = FakeSocket(instrument)
    with patch("dualcam.dg645.socket.create_connection", return_value=mock_socket):
        client = DG645("offline-fixture", timeout=.6)
        try:
            yield client, instrument
        finally:
            client.close()


class TestDG645(unittest.TestCase):
    def test_telnet_echo_single_event_and_derived_t1(self):
        with simulator() as (dg, inst):
            assert "DG645" in dg.connect()
            assert inst.shots == 0
            snap = dg.configure({})
            assert snap["absolute_delays_s"]["C"] == snap["absolute_delays_s"]["E"] == 0
            assert snap["absolute_delays_s"]["D"] == snap["absolute_delays_s"]["F"] == 20e-6
            assert snap["cycle_duration_s"] == .150000025
            assert snap["absolute_delays_s"]["G"] == snap["absolute_delays_s"]["H"] == 0
            assert inst.shots == 0
            dg.fire_once()
            assert dg.wait_idle(1)["insr"] & 4
            assert inst.shots == 1
            with self.assertRaisesRegex(DG645Error, "No unused configured"):
                dg.fire_once()
            assert inst.shots == 1
            assert not any(cmd.startswith(("*RST", "*RCL", "DLAY 1,")) for cmd in inst.commands)
            # A changed duration legitimately changes T1 and still verifies.
            snap = dg.configure({"valve_width_ms": 110})
            assert snap["cycle_duration_s"] == .160000025


    def test_pre_existing_errors_are_tagged_and_new_errors_stop_programming(self):
        with simulator() as (dg, inst):
            inst.errors.extend([111, 10])
            inst.esr = 32
            dg.connect()
            assert dg.diagnostics[0]["context"] == "pre_existing_on_connect"
            assert dg.diagnostics[0]["errors"] == [111, 10]
            inst.reject = "BURM 0"
            with self.assertRaisesRegex(DG645Error, "rejected BURM 0"):
                dg.configure({})
            assert inst.shots == 0
            assert "ADVT 0" not in inst.commands
            with self.assertRaises(DG645Error):
                dg.fire_once()
            assert inst.shots == 0


    def test_changed_readback_blocks_trigger(self):
        cases = [("LAMP? 1", "4.9"), ("LOFF? 2", "0.2"), ("LPOL? 3", "0"),
                 ("DLAY? 4", "0,+0.000010000000"), ("BURM?", "1")]
        for query, value in cases:
            with self.subTest(query=query), simulator() as (dg, inst):
                dg.connect()
                dg.configure({})
                inst.override[query] = value
                with self.assertRaisesRegex(DG645Error, "no trigger sent"):
                    dg.fire_once()
                assert inst.shots == 0


    def test_ack_connection_loss_never_retries_trigger(self):
        with simulator() as (dg, inst):
            dg.connect()
            dg.configure({})
            inst.disconnect_after_trigger = True
            with self.assertRaisesRegex(DG645TriggerUncertain, "may already have fired"):
                dg.fire_once()
            assert inst.shots == 1
            assert inst.commands.count("*TRG") == 1
            assert not dg.connected
            with self.assertRaises(DG645Error):
                dg.fire_once()
            assert inst.shots == 1


    def test_stop_does_not_cancel_already_scheduled_valve(self):
        with simulator() as (dg, inst):
            dg.connect()
            dg.configure({"valve_delay_ms": 0, "valve_width_ms": 100})
            dg.fire_once()
            count = len(inst.commands)
            stop = threading.Event()
            stop.set()
            started = time.monotonic()
            result = dg.wait_idle(1, stop)
            assert time.monotonic() - started >= .07
            assert result["idle"] and result["stop_requested"]
            assert inst.shots == 1
            assert all("?" in cmd for cmd in inst.commands[count:])


    def test_bad_reply_closes_stream_and_never_fires(self):
        with simulator() as (dg, inst):
            dg.connect()
            dg.configure({})
            inst.override["DLAY? 4"] = "garbage"
            with self.assertRaisesRegex(DG645Error, "Invalid C delay response"):
                dg.fire_once()
            assert not dg.connected
            assert inst.shots == 0


if __name__ == "__main__":
    unittest.main()
