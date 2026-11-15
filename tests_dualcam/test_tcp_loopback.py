"""Actual localhost TCP socket, no lab equipment or external network access."""
from contextlib import contextmanager
import os
import socket
import threading
import unittest

from dualcam.dg645 import DG645, DG645TriggerUncertain
from test_dg645 import Instrument


@contextmanager
def tcp_instrument(disconnect=False):
    if os.environ.get("GIC_SKIP_LOOPBACK") == "1":
        raise unittest.SkipTest("Local TCP blocked in validation environment; explicitly skipped")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(('127.0.0.1', 0))
    listener.listen(1)
    listener.settimeout(5)
    port = listener.getsockname()[1]
    instrument = Instrument()
    instrument.disconnect_after_trigger = disconnect
    failures = []

    def serve():
        try:
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(5)
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                for part in (b'\xff', b'\xfb\x01\xff', b'\xfd\x03', b'DG645 Telnet Session:\r', b'\x00'):
                    connection.sendall(part)
                line = bytearray()
                control = 0
                while True:
                    try:
                        data = connection.recv(4096)
                    except (ConnectionResetError, ConnectionAbortedError):
                        # Windows may report a peer close as WSAECONNABORTED
                        # instead of EOF. Errors while sending still fail.
                        break
                    if not data:
                        break
                    for byte in data:
                        if control:
                            control -= 1
                            continue
                        if byte == 255:
                            control = 2
                        elif byte in (10, 13):
                            if not line:
                                continue
                            command = line.decode('ascii')
                            line.clear()
                            answer = instrument.command(command)
                            if answer == 'DISCONNECT':
                                return
                            output = command.encode() + b'\r\n'
                            if answer is not None:
                                output += str(answer).encode() + b'\r\x00'
                            # Split numeric replies, echoes and terminators at
                            # arbitrary byte boundaries over a real socket.
                            for start in range(0, len(output), 3):
                                connection.sendall(output[start:start+3])
                        else:
                            line.append(byte)
        except Exception as exc:
            failures.append(exc)

    worker = threading.Thread(target=serve)
    worker.start()
    client = DG645('127.0.0.1', port, timeout=2)
    try:
        yield client, instrument
    finally:
        client.close()
        worker.join(6)
        listener.close()
        assert not worker.is_alive(), 'TCP simulator did not terminate'
        assert not failures, failures


class TCPLoopback(unittest.TestCase):
    def test_fragmentation_negotiation_and_one_pulse_cycle(self):
        with tcp_instrument() as (dg, device):
            dg.connect()
            self.assertEqual(device.shots, 0)
            dg.configure({})
            dg.fire_once()
            self.assertTrue(dg.wait_idle(2)['idle'])
            self.assertEqual(device.commands.count('*TRG'), 1)

    def test_disconnect_after_command_is_never_retried(self):
        with tcp_instrument(disconnect=True) as (dg, device):
            dg.connect()
            dg.configure({})
            with self.assertRaises(DG645TriggerUncertain):
                dg.fire_once()
            self.assertEqual(device.commands.count('*TRG'), 1)
            self.assertFalse(dg.connected)


if __name__ == '__main__':
    unittest.main()
