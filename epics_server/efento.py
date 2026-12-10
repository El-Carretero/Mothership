"""Read-only bridge to the existing Efento collector. No BLE or database access."""
import copy
import json
import math
import re
import threading
import time
import urllib.request
from urllib.parse import urlsplit


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


def age(now, stamp):
    stamp = number(stamp)
    return max(0., now-stamp) if stamp is not None and 0 < stamp <= now+5 else None


class EfentoBridge:
    def __init__(self, config):
        self.url = config.get('url', 'http://127.0.0.1:5080/api/status')
        url = urlsplit(self.url)
        if (url.scheme != 'http' or url.hostname != '127.0.0.1' or
                url.port not in range(5080, 5090) or url.path != '/api/status' or
                url.username or url.password or url.query or url.fragment):
            raise ValueError('Efento bridge permits only the PC01 loopback status API')
        self.sensors = []
        for item in config['sensors']:
            address = item['address'].upper()
            if not re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', address):
                raise ValueError('Invalid Efento sensor address')
            self.sensors.append(dict(address=address, id=address.replace(':',''), label=str(item.get('label',address))[:80]))
        if not 1 <= len(self.sensors) <= 8 or len({x['id'] for x in self.sensors}) != len(self.sensors):
            raise ValueError('Configure 1..8 unique Efento sensors')
        self.lock = threading.Lock()
        self.payload = None
        self.updated = None
        self.error = ''
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def accept(self, payload, now=None):
        now = time.time() if now is None else now
        if (not isinstance(payload, dict) or payload.get('version') != '2.2.2' or
                payload.get('demo') is not False or not isinstance(payload.get('devices'), list) or
                not isinstance(payload.get('health'), dict) or age(now, payload.get('server_time')) is None):
            raise ValueError('Expected real Efento Monitor 2.2.2 status')
        # Project only telemetry. Never forward settings, credentials, user roles,
        # cloud URLs, Google Sheets information or administrative capabilities.
        settings = payload.get('settings', {})
        device_fields = ('address','label','last_seen','last_new','time_utc','time_source','period_s',
                         'quality','status','storage_error','rssi','battery_ok')
        devices = {}
        for d in payload['devices']:
            if not isinstance(d, dict): continue
            address = str(d.get('address','')).upper()
            if address not in {s['address'] for s in self.sensors}: continue
            entry = {key:d.get(key) for key in device_fields}
            entry['measurements'] = [{key:m.get(key) for key in ('name','value','status','unit')}
                                     for m in d.get('measurements',[]) if isinstance(m,dict)]
            devices[address] = entry
        health = payload['health']
        projected = dict(version=payload['version'], source_time=payload['server_time'], devices=devices,
            health={k:health.get(k) for k in ('alive','scanner','updated','saved','last_commit','dropped','rejected')},
            storage_error=bool(health.get('storage_error')), records=number(payload.get('counts',{}).get('samples')),
            alarm_count=len(payload.get('alarms',[])), offline_s=number(settings.get('offline_s')) or 90,
            stale_multiplier=number(settings.get('stale_multiplier')) or 3)
        with self.lock:
            self.payload, self.updated, self.error = projected, now, ''

    def poll(self):
        try:
            request = urllib.request.Request(self.url, headers={'Accept':'application/json'}, method='GET')
            with self.opener.open(request, timeout=2) as response:
                body = response.read(262145)
                if len(body) > 262144: raise ValueError('Efento response too large')
                payload = json.loads(body)
            self.accept(payload)
        except Exception as exc:
            with self.lock: self.error = type(exc).__name__

    def run(self, stop):
        while not stop.is_set():
            self.poll()
            stop.wait(2)

    def snapshot(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            p, updated, error = copy.deepcopy(self.payload), self.updated, self.error
        p = p or {}
        source_age = age(now, p.get('source_time'))
        fetch_age = age(now, updated)
        connected = bool(not error and source_age is not None and source_age <= 15 and
                         fetch_age is not None and fetch_age <= 15)
        health = p.get('health',{})
        heartbeat_age = age(now, health.get('updated'))
        alive = bool(connected and health.get('alive') is True and health.get('scanner') == 'scanning' and
                     heartbeat_age is not None and heartbeat_age < 30)
        sensors = []
        for configured in self.sensors:
            d = p.get('devices',{}).get(configured['address'],{})
            radio_age = age(now,d.get('last_seen'))
            sample_age = age(now,d.get('last_new'))
            period = number(d.get('period_s')) or 900
            threshold = max(60, period * p.get('stale_multiplier',3))
            if not connected: status = 'SOURCE_UNAVAILABLE'
            elif not alive: status = 'COLLECTOR_OFFLINE'
            elif not d: status = 'WAITING'
            elif p.get('storage_error') or d.get('storage_error'): status = 'STORAGE_ERROR'
            elif radio_age is None or radio_age > p.get('offline_s',90): status = 'OFFLINE'
            elif sample_age is None or sample_age > threshold: status = 'STALE'
            elif d.get('quality') != 'verified' or d.get('status') not in ('ok','warning'): status = 'UNVERIFIED'
            else: status = 'WARNING' if d.get('battery_ok') is False or d.get('status') == 'warning' else 'OK'
            readings = {m['name']:m for m in d.get('measurements',[])}
            values = {}
            for metric, unit, low, high in (('temperature','°C',-273.15,4000),('humidity','% RH',0,100)):
                m = readings.get(metric,{})
                value = number(m.get('value'))
                valid = bool(status in ('OK','WARNING') and m.get('status') == 'ok' and
                             m.get('unit') == unit and value is not None and low <= value <= high)
                values[metric] = value if valid else None
                values[metric+'_valid'] = valid
            if status == 'OK' and not all(values[k] for k in ('temperature_valid','humidity_valid')):
                status = 'SENSOR_ERROR'
            sensors.append(dict(configured, label=str(d.get('label') or configured['label'])[:80],
                **values, status=status, sample_time=number(d.get('time_utc')), sample_age=sample_age,
                last_seen=number(d.get('last_seen')), radio_age=radio_age, period_s=period,
                rssi=number(d.get('rssi')), battery_ok=d.get('battery_ok'),
                quality=d.get('quality'), time_source=d.get('time_source')))
        status = 'OK' if connected and alive else 'COLLECTOR_OFFLINE' if connected else 'SOURCE_UNAVAILABLE'
        if status == 'OK' and any(s['status'] != 'OK' for s in sensors): status = 'WARNING'
        return dict(enabled=True, read_only=True, status=status, connected=connected, version=p.get('version'),
            updated=updated, source_time=p.get('source_time'), source_age=source_age,
            collector_alive=alive, scanner=health.get('scanner'), records=p.get('records'),
            last_commit=health.get('last_commit'), dropped=health.get('dropped'), rejected=health.get('rejected'),
            storage_error=p.get('storage_error',False), alarm_count=p.get('alarm_count',0),
            sensors=sensors, error=error)
