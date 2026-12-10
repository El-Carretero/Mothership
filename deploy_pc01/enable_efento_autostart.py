"""Enable Efento's existing login-start setting without restarting its collector."""
import json
import os
from pathlib import Path
import re
import subprocess
import time
import urllib.request

URL='http://127.0.0.1:5080'
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
def read(path):
    with opener.open(URL+path,timeout=8) as response:return json.load(response)

before=read('/api/status')
assert before['version']=='2.2.2' and before['demo'] is False
with opener.open(URL+'/',timeout=8) as response:html=response.read().decode('utf-8')
token=re.search(r'<meta name="monitor-token" content="([^"]+)">',html).group(1)
request=urllib.request.Request(URL+'/api/settings',data=b'{"autostart":true}',
    headers={'Content-Type':'application/json','X-Monitor-Token':token,'Origin':URL},method='POST')
with opener.open(request,timeout=8) as response:assert json.load(response)['autostart'] is True
after=read('/api/status')
assert after['health']['run_id']==before['health']['run_id'], 'Collector unexpectedly restarted'
assert all(after['settings'][key]==value for key,value in before['settings'].items() if key!='autostart')
startup=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/Startup/EfentoLabMonitor.vbs'
assert startup.is_file()
text=startup.read_text(encoding='utf-16')
assert 'Efento_Lab_Monitor_v2.2.2_Windows' in text and '--no-browser' in text
assert str(Path(os.environ['LOCALAPPDATA'])/'EfentoLabMonitor/data') in text
# Exercise the exact startup entry. The application lock prevents duplicates.
subprocess.run(['wscript.exe',str(startup)],check=True,timeout=10)
time.sleep(3)
assert read('/api/status')['health']['run_id']==before['health']['run_id']
print(json.dumps(dict(autostart=True,trigger='user_login',version=after['version'],
    collector_unchanged=True,collector_run_id=after['health']['run_id'],
    settings_preserved=True,samples=after['counts']['samples'],startup=str(startup))))
