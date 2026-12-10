"""caproto 1.3.0 asyncio listener lifecycle on Windows.

Keep the asyncio.Server objects so their accept operations are closed before
caproto closes the underlying sockets. This avoids dangling Proactor accept
tasks (WinError 995) and invalid Selector handles (WinError 10038) on shutdown.
The transport wrapper is an internal API, hence the pinned caproto version.
"""
import asyncio
from caproto.asyncio.server import Context
from caproto.asyncio.utils import _TransportWrapper


class ManagedContext(Context):
    def __init__(self, *args, **kwargs):
        self.listeners = []
        super().__init__(*args, **kwargs)

    async def server_accept_loop(self, sock):
        def accepted(reader, writer):
            transport = _TransportWrapper(reader, writer)
            self.server_tasks.create(self.tcp_handler(transport, transport.getpeername()))
        self.listeners.append(await asyncio.start_server(accepted, sock=sock))

    async def close_listeners(self):
        for server in self.listeners:
            server.close()
            server.close_clients()
        for server in self.listeners: await server.wait_closed()
