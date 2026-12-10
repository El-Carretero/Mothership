"""Loopback EPICS IOC with local simulation or subnet-limited read-only web viewing."""
import argparse
import asyncio
import os
import ipaddress
from pathlib import Path
import signal
import subprocess
import sys
import time


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'): stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--simulate', action='store_true')
    mode.add_argument('--monitor-config', type=Path)
    parser.add_argument('--component', choices=['all','ioc','web'], default='all')
    parser.add_argument('--data-dir', type=Path, default=Path('simulation-data'))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--ca-port', type=int, default=6064)
    parser.add_argument('--web-host', default='127.0.0.1')
    parser.add_argument('--allow-host', action='append', default=[])
    parser.add_argument('--allow-client-subnet', action='append', default=[])
    args = parser.parse_args()
    prefix = 'MS:SIM:' if args.simulate else 'MS:P01:'
    try:
        web_address=ipaddress.ip_address(args.web_host)
        for subnet in args.allow_client_subnet: ipaddress.ip_network(subnet)
    except ValueError as exc: parser.error(str(exc))
    if not web_address.is_loopback and (args.simulate or not args.allow_client_subnet or not args.allow_host):
        parser.error('LAN binding requires hardware monitor mode, an allowed host and a client subnet')
    if not 1024 <= args.port <= 65535 or not 1024 <= args.ca_port <= 65533 or args.port in (args.ca_port,args.ca_port+1):
        parser.error('Choose separate unprivileged HTTP and CA ports')
    # Override inherited discovery; do not contact any campus or equipment subnet.
    os.environ.update(EPICS_CA_ADDR_LIST=f'127.0.0.1:{args.ca_port}', EPICS_CA_AUTO_ADDR_LIST='NO',
        EPICS_CA_SERVER_PORT=str(args.ca_port), EPICS_CA_REPEATER_PORT=str(args.ca_port+1),
        EPICS_CAS_SERVER_PORT=str(args.ca_port), EPICS_CAS_AUTO_BEACON_ADDR_LIST='NO',
        EPICS_CAS_BEACON_ADDR_LIST=f'127.0.0.1:{args.ca_port+1}', EPICS_CA_MAX_ARRAY_BYTES='131072')
    if args.component == 'ioc':
        from .ca_context import ManagedContext
        if args.simulate:
            from .ioc import MothershipIOC as IOC
            from .runtime import Runtime
            runtime = Runtime(args.data_dir, simulate=True)
        else:
            from .monitor_ioc import MonitorIOC as IOC
            from .monitor import MonitorRuntime
            runtime = MonitorRuntime(args.data_dir, args.monitor_config)
        async def serve():
            context = ManagedContext(IOC(runtime,prefix=prefix).pvdb,interfaces=['127.0.0.1'])
            task = asyncio.create_task(context.run())
            try:
                while not (args.data_dir/'SHUTDOWN').exists():
                    if task.done(): await task
                    await asyncio.sleep(.2)
            finally:
                await context.close_listeners()
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        try: asyncio.run(serve())
        except KeyboardInterrupt: pass
        finally: runtime.close()
    elif args.component == 'web':
        import uvicorn
        from .gateway import create_app
        frontend = Path(__file__).resolve().parents[1]/'control_ui/dist'
        async def serve_web():
            server = uvicorn.Server(uvicorn.Config(create_app(args.data_dir,prefix=prefix,frontend=frontend,read_only=not args.simulate,
                allowed_hosts=['127.0.0.1','localhost',*args.allow_host],allowed_clients=args.allow_client_subnet),
                host=args.web_host,port=args.port,log_level='warning',proxy_headers=False))
            task = asyncio.create_task(server.serve())
            while not (args.data_dir/'SHUTDOWN').exists() and not task.done():
                await asyncio.sleep(.2)
            server.should_exit = True
            await task
        try: asyncio.run(serve_web())
        except KeyboardInterrupt: pass
    else:
        args.data_dir.mkdir(parents=True,exist_ok=True)
        shutdown = args.data_dir/'SHUTDOWN'
        if shutdown.exists(): shutdown.unlink()
        children=[]
        try:
            for component in ('ioc','web'):
                mode_args = ['--simulate'] if args.simulate else ['--monitor-config',str(args.monitor_config.resolve())]
                web_args=['--web-host',args.web_host]
                for host in args.allow_host: web_args.extend(['--allow-host',host])
                for subnet in args.allow_client_subnet: web_args.extend(['--allow-client-subnet',subnet])
                children.append(subprocess.Popen([sys.executable,'-m','epics_server',*mode_args,'--component',component,
                    '--data-dir',str(args.data_dir.resolve()),'--port',str(args.port),'--ca-port',str(args.ca_port),*web_args]))
            label = 'SIMULATION ONLY' if args.simulate else 'REAL HARDWARE READ ONLY'
            print(f'{label} - http://127.0.0.1:{args.port} | {prefix} | Ctrl+C to stop',flush=True)
            while not shutdown.exists():
                for child in children:
                    if child.poll() is not None: raise RuntimeError(f'Component exited: {child.returncode}')
                time.sleep(.2)
        except KeyboardInterrupt: pass
        finally:
            shutdown.touch()
            for child in children:
                try: child.wait(timeout=25)
                except subprocess.TimeoutExpired: child.terminate()
                child.wait(timeout=10)


if __name__ == '__main__': main()
