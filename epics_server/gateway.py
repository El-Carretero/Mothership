"""HTTP gateway is a CA client, with read-only access to saved experiment files."""
import asyncio
from contextlib import asynccontextmanager
import io
import json
import ipaddress
import hmac
from pathlib import Path
import threading
import time
from uuid import UUID
from urllib.parse import urlparse
from caproto.threading.client import Context
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from .ioc import decode
from .models import Command, Recipe, encode
from .analysis_worker import read_frame
from .hardware_models import HardwareCommand, sign_command


class CAClient:
    def __init__(self, prefix):
        self.context = Context(timeout=3)
        self.prefix = prefix
        self.lock = threading.Lock()
        self.pvs = {}

    def pv(self, name):
        if name not in self.pvs:
            self.pvs[name] = self.context.get_pvs(self.prefix+name)[0]
        pv = self.pvs[name]
        pv.wait_for_connection(timeout=3)
        return pv

    def read(self, name):
        return json.loads(decode(self.pv(name).read(timeout=3).data))

    def submit(self, command):
        with self.lock:
            # CA CHAR waveforms are byte arrays. ASCII escaping preserves Korean
            # experiment names regardless of the client's default CA encoding.
            body=command if isinstance(command,dict) else command.model_dump(mode='json')
            self.pv('CMD:SUBMIT').write(encode(body), wait=True, timeout=4)
            return self.lookup_unlocked(body['id'])

    def lookup_unlocked(self, key):
        self.pv('CMD:LOOKUP').write(str(key), wait=True, timeout=3)
        result = self.read('CMD:LOOKUP:RESULT')
        if result and result.get('id') != str(key): raise RuntimeError('CA result correlation mismatch')
        return result

    def lookup(self, key):
        with self.lock: return self.lookup_unlocked(key)

    def close(self): self.context.disconnect()


def create_app(data_dir, prefix='MS:SIM:', frontend=None, read_only=False, allowed_hosts=None, allowed_clients=None,
               operator_key=None, require_tls=True):
    if allowed_clients and not read_only and not operator_key:
        raise ValueError('LAN access is supported only by the read-only hardware monitor')
    hosts={host.lower() for host in (allowed_hosts or ('127.0.0.1','localhost','testserver'))}
    networks=[ipaddress.ip_network(value) for value in (allowed_clients or [])]
    runs = Path(data_dir).resolve()/'runs'
    hardware_runs=Path(data_dir).resolve()/'hardware-runs'
    ca = CAClient(prefix)
    @asynccontextmanager
    async def lifespan(app):
        yield
        await asyncio.to_thread(ca.close)
    app = FastAPI(title='Mothership EPICS', lifespan=lifespan,
                  docs_url=None if read_only else '/docs', redoc_url=None if read_only else '/redoc',
                  openapi_url=None if read_only else '/openapi.json')

    @app.middleware('http')
    async def local_origin(request: Request, call_next):
        # An explicit LAN subnet grants telemetry access only; forwarded IPs are not trusted.
        host = request.url.hostname or ''
        if host.lower() not in hosts: return Response('Invalid host', status_code=403)
        if networks:
            try: peer=ipaddress.ip_address(request.client.host)
            except (ValueError, AttributeError): return Response('Invalid client',status_code=403)
            if not peer.is_loopback and not any(peer in network for network in networks):
                return Response('Client network not allowed',status_code=403)
        if read_only:
            if request.method not in ('GET','HEAD','OPTIONS'):
                return Response('Read-only monitor; all writes disabled',status_code=403)
            if request.url.path.startswith('/api/') and request.url.path not in ('/api/state','/api/pvs'):
                return Response('Only device status is available',status_code=403)
        if request.method not in ('GET','HEAD','OPTIONS'):
            origin = request.headers.get('origin')
            if origin and (urlparse(origin).netloc != request.headers.get('host') or urlparse(origin).scheme!=request.url.scheme):
                return Response('Same-origin requests only', status_code=403)
        protected=(request.method not in ('GET','HEAD','OPTIONS') or request.url.path.startswith('/api/commands/'))
        if operator_key and protected:
            if require_tls and request.url.scheme!='https':return Response('HTTPS required for hardware control',status_code=403)
            supplied=request.headers.get('authorization','')
            if not hmac.compare_digest(supplied,'Bearer '+operator_key):
                return Response('Operator authentication required',status_code=401)
        return await call_next(request)

    async def call(fn, *args):
        try: return await asyncio.to_thread(fn, *args)
        except Exception as exc: raise HTTPException(503, f'EPICS unavailable: {str(exc)[:200]}') from exc

    @app.get('/api/state')
    async def state():
        value = await call(ca.read, 'SYS:SNAPSHOT')
        if not value or time.time()-value.get('time',0)>3: raise HTTPException(503,'IOC telemetry stale')
        value['gateway_read_only']=read_only
        return value

    @app.get('/api/pvs')
    async def pvs():
        return dict(prefix=prefix, transport='EPICS Channel Access', simulation_only=prefix=='MS:SIM:',
                    read_only=read_only, command_pv=None if read_only else prefix+'CMD:SUBMIT',
                    stop_pv=None if read_only else prefix+'STOP:REQUEST')

    @app.post('/api/commands', status_code=202)
    async def submit(request: Request):
        if read_only: raise HTTPException(403, 'Read-only hardware monitor; commands disabled')
        try:
            raw=await request.json()
            command=(HardwareCommand if operator_key else Command).model_validate(raw)
        except ValueError as exc:raise HTTPException(422,str(exc)) from exc
        if operator_key:
            body=command.model_dump(mode='json');body['_proof']=sign_command(body,operator_key)
            return await call(ca.submit, body)
        return await call(ca.submit, command)

    @app.post('/api/auth')
    async def authenticate():
        if not operator_key:raise HTTPException(404)
        return {'authenticated':True}

    @app.get('/api/commands/{key}')
    async def result(key: UUID):
        if read_only: raise HTTPException(403, 'Read-only hardware monitor; commands disabled')
        return await call(ca.lookup, key)

    @app.post('/api/recipes/validate')
    async def validate(recipe: Recipe):
        if operator_key:raise HTTPException(403,'Simulation recipes cannot operate hardware')
        return dict(recipe=recipe.model_dump(), plan=recipe.plan(), revision=recipe.revision())

    @app.get('/api/hardware-runs')
    async def hardware_records():
        rows=[]
        for path in hardware_runs.glob('*/record.json'):
            try:rows.append(json.loads(path.read_text(encoding='utf-8')))
            except (ValueError,OSError):continue
        return sorted(rows,key=lambda row:row['created'],reverse=True)[:100]

    @app.get('/api/hardware-runs/{run_id}/preview/{role}')
    async def hardware_preview(run_id:UUID,role:str):
        if role not in ('nomarski','mach_zehnder'):raise HTTPException(404)
        root=hardware_runs/str(run_id)
        paths=sorted(root.glob(f'images/*/{role}/raw/*.tif*'))
        if not paths:raise HTTPException(404,'No saved frames')
        path=paths[-1].resolve()
        if not path.is_relative_to(root.resolve()):raise HTTPException(403)
        def render():
            from dualcam.storage import read_image
            pixels=read_image(path)
            output=io.BytesIO();Image.fromarray((pixels/16).clip(0,255).astype('uint8')).save(output,format='PNG')
            return output.getvalue()
        return Response(await asyncio.to_thread(render),media_type='image/png')

    @app.get('/api/runs')
    async def list_runs():
        rows = []
        for path in runs.glob('*/manifest.json'):
            try: rows.append(json.loads(path.read_text(encoding='utf-8')))
            except (ValueError, OSError): continue
        return sorted(rows, key=lambda row:row['created'], reverse=True)

    def run_root(run_id):
        path = runs/str(run_id)
        if not (path/'manifest.json').is_file(): raise HTTPException(404,'Unknown experiment')
        return path

    @app.get('/api/runs/{run_id}')
    async def run_detail(run_id: UUID):
        root = run_root(run_id)
        manifest = json.loads((root/'manifest.json').read_text(encoding='utf-8'))
        cycles = []
        for path in sorted(root.glob('condition-*/cycle-*/run_report.json')):
            report = json.loads(path.read_text(encoding='utf-8'))
            cycles.append(dict(path=path.parent.relative_to(root).as_posix(), report=report))
        analyses = [json.loads(path.read_text(encoding='utf-8')) for path in root.glob('analysis/*/index.json')]
        return dict(manifest=manifest, recipe=json.loads((root/'recipe.json').read_text(encoding='utf-8')), cycles=cycles, analyses=analyses)

    @app.get('/api/runs/{run_id}/preview/{role}')
    async def preview(run_id: UUID, role: str, frame: int=-1):
        if role not in ('nomarski','mach_zehnder'): raise HTTPException(404)
        root = run_root(run_id)
        paths = sorted(root.glob('condition-*/cycle-*/continuous/frames.jsonl'))
        if not paths: raise HTTPException(404,'No saved frames')
        ledger = paths[-1]
        try:
            rows = [json.loads(row) for row in ledger.read_text(encoding='utf-8').splitlines() if row.strip()]
            rows = [row for row in rows if row['role'] == role]
            entry = rows[frame]
            pixels = await asyncio.to_thread(read_frame, ledger.parent.parent, entry)
            output = io.BytesIO()
            Image.fromarray((pixels/16).astype('uint8')).save(output, format='PNG')
            return Response(output.getvalue(), media_type='image/png')
        except (OSError, ValueError, IndexError): raise HTTPException(409,'Frame not finalized or invalid')

    @app.get('/api/runs/{run_id}/analysis/{revision}/{name}')
    async def analysis_image(run_id: UUID, revision: UUID, name: str):
        root = run_root(run_id)/'analysis'/str(revision)
        index = root/'index.json'
        if not index.is_file(): raise HTTPException(404,'Analysis not complete')
        files = {row['image'] for row in json.loads(index.read_text(encoding='utf-8'))['results']}
        if name not in files or Path(name).name != name: raise HTTPException(404)
        return FileResponse(root/name,media_type='image/png')

    if frontend and Path(frontend).is_dir(): app.mount('/',StaticFiles(directory=frontend,html=True),name='control-ui')
    return app
