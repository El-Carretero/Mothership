"""Transport failure tests with byte-level fake serial IO; no physical hardware."""
from concurrent.futures import CancelledError
from pathlib import Path
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_core as app


class WireStore:
    def __init__(self):
        self.records = []
    def wire(self, source, direction, data, baud=0):
        self.records.append((source, direction, bytes(data), baud))
    def event(self, *args, **kwargs):
        pass


class FakeSerial:
    def __init__(self, reply=b"OK\r", orphan=b"", short_write=False, read_error=None, max_chunk=512):
        self.reply = reply
        self.rx = bytearray(orphan)
        self.short_write = short_write
        self.read_error = read_error
        self.max_chunk = max_chunk
        self.writes = []
        self.is_open = True
        self.cancelled_read = False
        self.cancelled_write = False

    @property
    def in_waiting(self):
        return len(self.rx)

    def write(self, data):
        self.writes.append(bytes(data))
        self.rx.extend(self.reply)
        return len(data) - 1 if self.short_write else len(data)

    def read(self, size):
        if self.read_error:
            raise self.read_error
        size = min(size, len(self.rx), self.max_chunk)
        result = bytes(self.rx[:size])
        del self.rx[:size]
        if not result:
            time.sleep(.002)
        return result

    def cancel_read(self):
        self.cancelled_read = True

    def cancel_write(self):
        self.cancelled_write = True

    def close(self):
        self.is_open = False


class BlockingFaultTransport:
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.commands = []

    def exchange(self, command, cancel):
        self.commands.append(command)
        if command == "RF1":
            self.started.set()
            if not self.release.wait(1):
                raise app.CommunicationError("Test transaction barrier timed out")
            raise app.CommunicationError("USB transaction failed")
        return "0" if command.startswith("RF") else "OK"

    def request_cancel(self):
        self.release.set()

    def close(self):
        pass


class SerialTransportTests(unittest.TestCase):
    def make(self, reply=b"OK\r", **kwargs):
        store = WireStore()
        cfg = app.ChannelConfig(serial_timeout=.1)
        ser = FakeSerial(reply, **kwargs)
        transport = app.SerialNEXTransport(cfg, store)
        transport.ser = ser
        self.addCleanup(transport.close)
        return transport, ser, store

    def test_fragmented_complete_cr_reply_and_exact_command_frame(self):
        transport, ser, store = self.make(b"12.5\r", max_chunk=1)
        self.assertEqual(transport.exchange("RF1", threading.Event()), "12.5")
        self.assertEqual(ser.writes, [b"#RF1\r"])
        self.assertEqual([r[1] for r in store.records], ["TX", "RX"])
        self.assertEqual(store.records[-1][2], b"12.5\r")

    def test_crlf_configuration_requires_complete_crlf(self):
        transport, ser, _ = self.make(b"OK\r\n", max_chunk=1)
        transport.cfg.terminator = "CRLF"
        self.assertEqual(transport.exchange("SS1 0", threading.Event()), "OK")
        self.assertEqual(ser.writes, [b"#SS1 0\r\n"])

    def test_empty_reply_times_out_and_closes_port(self):
        transport, ser, store = self.make(b"")
        with self.assertRaisesRegex(app.CommunicationError, "Response timeout"):
            transport.exchange("RF1", threading.Event())
        self.assertFalse(ser.is_open)
        self.assertIsNone(transport.ser)
        self.assertEqual(store.records[-1][1:3], ("PARTIAL_RX", b""))

    def test_partial_numeric_reply_is_not_a_valid_flow_response(self):
        transport, ser, store = self.make(b"123.4")
        with self.assertRaisesRegex(app.CommunicationError, "Incomplete response"):
            transport.exchange("RF1", threading.Event())
        self.assertFalse(ser.is_open)
        self.assertEqual(store.records[-1][1:3], ("PARTIAL_RX", b"123.4"))

    def test_multiple_reply_lines_are_rejected(self):
        transport, ser, _ = self.make(b"OK\rOK\r")
        with self.assertRaisesRegex(app.ProtocolError, "Multiple/unexpected"):
            transport.exchange("SS1 0", threading.Event())
        self.assertFalse(ser.is_open)

    def test_orphan_numeric_response_is_logged_without_sending_new_command(self):
        transport, ser, store = self.make(b"OK\r", orphan=b"10\r")
        with self.assertRaisesRegex(app.ProtocolError, "pending response"):
            transport.exchange("SS1 0", threading.Event())
        self.assertEqual(ser.writes, [])
        self.assertFalse(ser.is_open)
        self.assertEqual(store.records[0][1:3], ("ORPHAN_RX", b"10\r"))

    def test_whitespace_orphan_is_retained_then_next_transaction_can_complete(self):
        transport, ser, store = self.make(b"12.5\r", orphan=b"\r\n \t")
        self.assertEqual(transport.exchange("RF1", threading.Event()), "12.5")
        self.assertEqual(ser.writes, [b"#RF1\r"])
        self.assertEqual(store.records[0][1:3], ("ORPHAN_RX", b"\r\n \t"))

    def test_non_ascii_reply_is_rejected_and_port_closed(self):
        transport, ser, _ = self.make(b"\xff\r")
        with self.assertRaisesRegex(app.ProtocolError, "Non-ASCII"):
            transport.exchange("RF1", threading.Event())
        self.assertFalse(ser.is_open)

    def test_oversized_reply_is_bounded(self):
        transport, ser, _ = self.make(b"9" * 600)
        with self.assertRaisesRegex(app.ProtocolError, "longer than 512"):
            transport.exchange("RF1", threading.Event())
        self.assertFalse(ser.is_open)

    def test_incomplete_write_never_becomes_acknowledged(self):
        transport, ser, _ = self.make(short_write=True)
        with self.assertRaisesRegex(app.CommunicationError, "Incomplete serial write"):
            transport.exchange("SS1 0", threading.Event())
        self.assertFalse(ser.is_open)

    def test_serial_read_error_closes_port(self):
        transport, ser, _ = self.make(read_error=OSError("USB disconnected"))
        with self.assertRaisesRegex(OSError, "USB disconnected"):
            transport.exchange("RF1", threading.Event())
        self.assertFalse(ser.is_open)

    def test_cancelled_request_does_not_write(self):
        transport, ser, _ = self.make()
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(CancelledError):
            transport.exchange("SS1 40", cancel)
        self.assertEqual(ser.writes, [])
        self.assertFalse(ser.is_open)

    def test_transport_cancellation_invokes_both_serial_cancel_methods(self):
        transport, ser, _ = self.make()
        transport.request_cancel()
        self.assertTrue(ser.cancelled_read)
        self.assertTrue(ser.cancelled_write)
        with self.assertRaises(CancelledError):
            transport.exchange("SS1 40", threading.Event())
        self.assertEqual(ser.writes, [])

    def test_setpoint_bus_accepts_only_verified_ok_not_empty_error_echo_or_number(self):
        for reply in (b"\r", b"INVALID\r", b"?!\r", b"10\r", b"#SS1 0\r", b"ACK\r"):
            with self.subTest(reply=reply):
                transport, _, store = self.make(reply)
                bus = app.NEXBus(transport, transport.cfg, store)
                try:
                    with self.assertRaises(app.ProtocolError):
                        bus.submit(1, "SS", 0, threading.Event()).result(timeout=1)
                    self.assertEqual(bus.fault_epoch, 1)
                finally:
                    bus.close()

    def test_flow_bus_checks_channel_and_full_number(self):
        for reply in (b"#RF2 10\r", b"12garbage\r", b"ERR 4\r", b"\r", b"NaN\r"):
            with self.subTest(reply=reply):
                transport, _, store = self.make(reply)
                bus = app.NEXBus(transport, transport.cfg, store)
                try:
                    with self.assertRaises((app.ProtocolError, app.ValidationError)):
                        bus.submit(1, "RF", None, threading.Event()).result(timeout=1)
                    self.assertEqual(bus.fault_epoch, 1)
                finally:
                    bus.close()

    def test_bus_success_has_ack_receipt_and_fresh_timestamp(self):
        transport, ser, store = self.make(b"OK\r")
        bus = app.NEXBus(transport, transport.cfg, store)
        before = time.monotonic()
        try:
            receipt = bus.submit(1, "SS", 0, threading.Event()).result(timeout=1)
            self.assertIsInstance(receipt, app.Receipt)
            self.assertTrue(receipt.acknowledged)
            self.assertGreaterEqual(receipt.mono, before)
            self.assertEqual(receipt.command, "SS1 0")
            self.assertEqual(bus.fault_epoch, 0)
        finally:
            bus.close()
        self.assertFalse(ser.is_open)
        self.assertFalse(bus.thread.is_alive())

    def test_bus_fault_rejects_queued_mutations_but_keeps_stop_and_diagnostics(self):
        transport = BlockingFaultTransport()
        bus = app.NEXBus(transport, app.ChannelConfig(), WireStore())
        cancel = threading.Event()
        try:
            failed = bus.submit(1, "RF", None, cancel)
            self.assertTrue(transport.started.wait(1))
            queued_setpoint = bus.submit(2, "SS", 20, cancel, priority=1)
            queued_enable = bus.submit(2, "SF", True, cancel, priority=1)
            stop = bus.submit(1, "SS", 0, cancel, priority=0)
            diagnostic = bus.submit(2, "RF", None, cancel)
            transport.release.set()
            with self.assertRaises(app.CommunicationError):
                failed.result(timeout=1)
            self.assertTrue(stop.result(timeout=1).acknowledged)
            self.assertEqual(diagnostic.result(timeout=1).value, 0)
            for request in (queued_setpoint, queued_enable):
                with self.assertRaises(app.CommunicationError):
                    request.result(timeout=1)
            self.assertNotIn("SS2 20", transport.commands)
            self.assertNotIn("SF2 1", transport.commands)
        finally:
            transport.release.set()
            bus.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
