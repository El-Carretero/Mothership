import json
import sqlite3
import threading
import time
from pathlib import Path
from .models import encode


class Journal:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS commands (id TEXT PRIMARY KEY, body TEXT NOT NULL, result TEXT NOT NULL, updated REAL NOT NULL)')
        # A crash never authorizes replay of an accepted physical operation.
        with self.db:
            for key, result in self.db.execute('SELECT id,result FROM commands').fetchall():
                value = json.loads(result)
                if value['status'] in ('accepted', 'running'):
                    value.update(status='interrupted', message='Service restarted; no automatic replay')
                    self.db.execute('UPDATE commands SET result=?,updated=? WHERE id=?', (encode(value), time.time(), key))

    def reserve(self, command):
        body = command.model_dump_json()
        key = str(command.id)
        with self.lock, self.db:
            row = self.db.execute('SELECT body,result FROM commands WHERE id=?', (key,)).fetchone()
            if row:
                if row[0] != body: raise ValueError('Request ID reused with a different payload')
                return json.loads(row[1]), False
            value = dict(id=key, action=command.action, status='accepted', message='Accepted by IOC', updated=time.time())
            self.db.execute('INSERT INTO commands VALUES (?,?,?,?)', (key, body, encode(value), time.time()))
            return value, True

    def update(self, key, status, message='', **fields):
        key = str(key)
        with self.lock, self.db:
            row = self.db.execute('SELECT result FROM commands WHERE id=?', (key,)).fetchone()
            value = json.loads(row[0])
            value.update(status=status, message=str(message)[:500], updated=time.time(), **fields)
            self.db.execute('UPDATE commands SET result=?,updated=? WHERE id=?', (encode(value), time.time(), key))
            return value

    def recent(self, limit=32):
        with self.lock:
            return {r[0]: json.loads(r[1]) for r in self.db.execute('SELECT id,result FROM commands ORDER BY updated DESC LIMIT ?', (limit,)).fetchall()}

    def get(self, key):
        with self.lock:
            row = self.db.execute('SELECT result FROM commands WHERE id=?', (str(key),)).fetchone()
            return json.loads(row[0]) if row else None

    def close(self):
        with self.lock: self.db.close()
