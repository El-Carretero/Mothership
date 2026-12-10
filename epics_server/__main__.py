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
    mode.add_argument('--control-config', type=Path)
    parser.add_argument('--operator-key-file',type=Path)
    parser.add_argument('--tls-cert',type=Path)
    parser.add_argument('--tls-key',type=Path)
    parser.add_argument('--viewer-port',type=int)
    parser.add_argument('--component', choices=['all','ioc','web'], default='all')
    parser.add_argument('--data-dir', type=Path, default=Path('simulation-data'))
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--ca-port', type=int, default=6064)
    parser.add_argument('--web-host', default='127.0.0.1')
    parser.add_argument('--allow-host', action='append', default=[])
    parser.add_argument('--allow-client-subnet', action='append', default=[])
    args = parser.parse_args()
    if args.control_config and not (args.operator_key_file and args.tls_cert and args.tls_key):
        parser.error('Hardware control requires an operator key and HTTPS certificate/key files')
    if args.viewer_port and (not args.control_config or args.viewer_port in (args.port,args.ca_port,args.ca_port+1) or not 1024<=args.viewer_port<=65535):
        parser.error('Viewer port must be separate and hardware control only')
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
        elif args.control_config:
            from .hardware_ioc import HardwareIOC as IOC
            from .hardware import HardwareRuntime, HardwareProfile
            from .hardware_models import read_operator_key
            runtime=HardwareRuntime(args.data_dir,HardwareProfile(args.control_config),read_operator_key(args.operator_key_file))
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
            from .hardware_models import read_operator_key
            key=read_operator_key(args.operator_key_file) if args.control_config else None
            common=dict(prefix=prefix,frontend=frontend,allowed_hosts=['127.0.0.1','localhost',*args.allow_host],allowed_clients=args.allow_client_subnet)
            server = uvicorn.Server(uvicorn.Config(create_app(args.data_dir,read_only=bool(args.monitor_config),operator_key=key,**common),
                host=args.web_host,port=args.port,log_level='warning',proxy_headers=False,
                ssl_certfile=str(args.tls_cert) if args.control_config else None,ssl_keyfile=str(args.tls_key) if args.control_config else None))
            servers=[server]
            if args.viewer_port:
                servers.append(uvicorn.Server(uvicorn.Config(create_app(args.data_dir,read_only=True,**common),
                    host=args.web_host,port=args.viewer_port,log_level='warning',proxy_headers=False)))
            tasks=[asyncio.create_task(s.serve()) for s in servers]
            while not (args.data_dir/'SHUTDOWN').exists() and not any(t.done() for t in tasks):
                await asyncio.sleep(.2)
            for s in servers:s.should_exit=True
            await asyncio.gather(*tasks)
        try: asyncio.run(serve_web())
        except KeyboardInterrupt: pass
    else:
        args.data_dir.mkdir(parents=True,exist_ok=True)
        shutdown = args.data_dir/'SHUTDOWN'
        if shutdown.exists(): shutdown.unlink()
        children=[]
        try:
            for component in ('ioc','web'):
                mode_args = ['--simulate'] if args.simulate else ['--control-config' if args.control_config else '--monitor-config',str((args.control_config or args.monitor_config).resolve())]
                if args.control_config:
                    for flag,value in (('--operator-key-file',args.operator_key_file),('--tls-cert',args.tls_cert),('--tls-key',args.tls_key)):
                        mode_args.extend([flag,str(value.resolve())])
                    if args.viewer_port:mode_args.extend(['--viewer-port',str(args.viewer_port)])
                web_args=['--web-host',args.web_host]
                for host in args.allow_host: web_args.extend(['--allow-host',host])
                for subnet in args.allow_client_subnet: web_args.extend(['--allow-client-subnet',subnet])
                children.append(subprocess.Popen([sys.executable,'-m','epics_server',*mode_args,'--component',component,
                    '--data-dir',str(args.data_dir.resolve()),'--port',str(args.port),'--ca-port',str(args.ca_port),*web_args]))
            label = 'SIMULATION ONLY' if args.simulate else 'REAL HARDWARE DISARMED AT BOOT' if args.control_config else 'REAL HARDWARE READ ONLY'
            print(f'{label} - http://127.0.0.1:{args.port} | {prefix} | Ctrl+C to stop',flush=True)
            while not shutdown.exists():
                for child in children:
                    if child.poll() is not None: raise RuntimeError(f'Component exited: {child.returncode}')
                time.sleep(.2)
        except KeyboardInterrupt: pass
        finally:
            shutdown.touch()
            for child in children:
                try: child.wait(timeout=90 if args.control_config else 25)
                except subprocess.TimeoutExpired: child.terminate()
                child.wait(timeout=10)


if __name__ == '__main__': main()
