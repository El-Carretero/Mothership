"""Package reviewed source and built UI; exclude environments and experiment data."""
from pathlib import Path
import hashlib
import json
import zipfile

root=Path(__file__).resolve().parents[1]
files=set()
for folder in ('epics_server','dualcam','integrated','temporal_v162'):
    files.update((root/folder).rglob('*.py'))
for name in ('app_core.py','shared_io.py','version.py','requirements-server.txt'):
    files.add(root/name)
files.update(path for path in (root/'control_ui/dist').rglob('*') if path.is_file())
files.update(path for path in (root/'deploy_pc01').iterdir() if path.suffix=='.ps1' or path.name.endswith('.example.json'))
files.add(root/'deploy_pc01/prepare_control.py')
output=root/'deploy_pc01/deployment.zip'
manifest={}
with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
    for path in sorted(files):
        if '__pycache__' in path.parts: continue
        name=path.relative_to(root).as_posix()
        archive.write(path,name)
        manifest[name]=hashlib.sha256(path.read_bytes()).hexdigest()
    archive.writestr('deployment-manifest.json',json.dumps(manifest,indent=2))
print(json.dumps(dict(files=len(manifest),bytes=output.stat().st_size,sha256=hashlib.sha256(output.read_bytes()).hexdigest())))
