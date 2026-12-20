"""Photos: written to the uploads folder as always, and kept at ImageKit as well.

    saving    the app writes the file into UPLOAD_FOLDER; a background thread copies
              it to ImageKit a few seconds later
    reading   path(name) is the file in UPLOAD_FOLDER, fetched back first if it was
              cleared from there
    removing  remove(name) deletes the file here, and the copy in the background

The folder keeps the newest photos (LOCAL_LIMIT); older ones stay at ImageKit only, so
the disk does not fill up. If ImageKit is down or full, photos wait in the folder and
a checklist can still be handed in. Without keys (a laptop, PythonAnywhere) the folder
is the only place, exactly as before.

Files at ImageKit are private: visitors get them only through this app, signed in. The
account is shared with other MCQ apps, so only files whose id is stored here are deleted.

What is where is noted in photos.db, apart from the app's own database: replacing that
one must not make this app forget which files are its own.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import logging
import os
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from contextlib import closing

import certifi
from flask import request

from server_settings import DATA_DIR, UPLOAD_FOLDER

try:
    import fcntl
except ImportError:                 # Windows: one process only, nothing to keep apart
    fcntl = None

ENDPOINT = os.environ.get('IMAGEKIT_URL_ENDPOINT', '').strip().rstrip('/')
PRIVATE_KEY = os.environ.get('IMAGEKIT_PRIVATE_KEY', '').strip()
FOLDER = '/mcq-restaurant'          # this app's own folder in the shared account

UPLOAD_API = 'https://upload.imagekit.io/api/v1/files/upload'
FILES_API = 'https://api.imagekit.io/v1/files/'

LOCAL_LIMIT = 500 * 1024 * 1024     # bytes kept in UPLOAD_FOLDER; the disk has 1 GB
SETTLE = 10                         # seconds a file is left alone: it may still be written
CHECK_EVERY = 600                   # seconds between looks when nothing happens
STOP_AFTER_FAILURES = 3
WEEK = 7 * 86400

# Only files that never change are copied: not temporary ones, and not the staff chart,
# which is replaced under the same name.
STAYS_HERE = ('.', '_', 'staff_structure_current')

DB_PATH = os.path.join(DATA_DIR, 'photos.db')

log = logging.getLogger(__name__)
_FAILURES = (OSError, http.client.HTTPException, ValueError, KeyError)
_TLS = ssl.create_default_context(cafile=certifi.where())

_something_changed = threading.Event()
_start_lock = threading.Lock()
_thread_pid = None


def on_imagekit() -> bool:
    return bool(ENDPOINT and PRIVATE_KEY)


def init_photos() -> None:
    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    with closing(_conn()) as conn, conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS stored_photos (
            name    TEXT PRIMARY KEY,
            size    INTEGER NOT NULL DEFAULT 0,
            file_id TEXT,
            url     TEXT,
            removed INTEGER NOT NULL DEFAULT 0
        )''')


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


# ── Used by the pages ────────────────────────────────────────────────────────

def path(name: str) -> str:
    """Where the photo is on this computer. There is no file if the photo does not exist."""
    name = os.path.basename(name or '')
    target = os.path.join(UPLOAD_FOLDER, name)
    if name and on_imagekit() and not os.path.exists(target):
        with closing(_conn()) as conn:
            row = conn.execute('SELECT url FROM stored_photos WHERE name=? AND removed=0',
                               (name,)).fetchone()
        if row and row['url']:
            try:
                _write(target, _download(row['url']))
            except _FAILURES as e:
                log.warning('Photo %s could not be fetched: %s', name, _reason(e))
    return target


def remove(name: str) -> None:
    name = os.path.basename(name or '')
    if not name:
        return
    if on_imagekit():
        # Noted even if it was not copied yet: it may be on its way right now.
        with closing(_conn()) as conn, conn:
            conn.execute('''INSERT INTO stored_photos (name, removed) VALUES (?,1)
                            ON CONFLICT(name) DO UPDATE SET removed=1''', (name,))
    try:
        os.remove(os.path.join(UPLOAD_FOLDER, name))
    except OSError:
        pass


def usage() -> dict:
    """All photos: how many, how many bytes, and how many are not at ImageKit yet."""
    here = {f.name: f.stat().st_size for f in _local_files()}
    with closing(_conn()) as conn:
        copied = {r['name']: r['size'] for r in conn.execute(
            'SELECT name, size FROM stored_photos WHERE removed=0 AND file_id IS NOT NULL')}
    return {'count': len(here.keys() | copied.keys()),
            'bytes': sum({**copied, **here}.values()),
            'waiting': len(here.keys() - copied.keys()) if on_imagekit() else 0}


def after_request(response):
    """Photos are only ever added or removed by a POST."""
    if on_imagekit():
        _start_thread()
        if request.method == 'POST':
            _something_changed.set()
    return response


# ── The folder ───────────────────────────────────────────────────────────────

def _local_files() -> list[os.DirEntry]:
    with os.scandir(UPLOAD_FOLDER) as entries:
        return [e for e in entries if e.is_file() and not e.name.startswith(STAYS_HERE)]


def _write(target: str, data: bytes) -> None:
    """Other requests see the whole file or none."""
    partial = os.path.join(UPLOAD_FOLDER, f'.{uuid.uuid4().hex}.part')
    with open(partial, 'wb') as f:
        f.write(data)
    os.replace(partial, target)


def _make_room() -> None:
    """Clear the oldest photos from the folder, but only those that are at ImageKit."""
    files = sorted((f.stat().st_mtime, f.stat().st_size, f.name) for f in _local_files())
    total = sum(size for _, size, _ in files)
    if total <= LOCAL_LIMIT:
        return
    with closing(_conn()) as conn:
        copied = {r['name'] for r in conn.execute(
            'SELECT name FROM stored_photos WHERE removed=0 AND file_id IS NOT NULL')}
    for _, size, name in files:
        if total <= LOCAL_LIMIT * 0.8:
            return
        if name in copied:
            try:
                os.remove(os.path.join(UPLOAD_FOLDER, name))
            except OSError:
                continue
            total -= size


# ── Bringing ImageKit up to date ─────────────────────────────────────────────

def _start_thread() -> None:
    """One thread per worker process. Not at import: threads do not survive the fork."""
    global _thread_pid
    with _start_lock:
        if _thread_pid != os.getpid():
            _thread_pid = os.getpid()
            threading.Thread(target=_run, daemon=True, name='photos').start()


def _run() -> None:
    while True:
        try:
            sync()
        except Exception:
            log.exception('Photos were not brought up to date')
        if _something_changed.wait(CHECK_EVERY):
            _something_changed.clear()      # before the pause: what comes during it gets its own round
            time.sleep(SETTLE + 1)


def sync() -> None:
    """Copy new photos to ImageKit and delete the removed ones there. One process at a time."""
    with open(os.path.join(DATA_DIR, 'photos.lock'), 'w') as lock:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        failures = 0
        for job in (_send_new, _delete_removed):
            for step in job():
                try:
                    step()
                except _FAILURES as e:
                    failures += 1
                    log.warning('ImageKit: %s failed: %s', job.__name__.strip('_'), _reason(e))
                    if failures == STOP_AFTER_FAILURES:
                        return          # the next round takes up where this one stopped
        _make_room()


def _send_new():
    with closing(_conn()) as conn:
        done = {r['name'] for r in conn.execute(
            'SELECT name FROM stored_photos WHERE file_id IS NOT NULL OR removed=1')}
    settled = time.time() - SETTLE
    for f in _local_files():
        try:
            if f.name not in done and f.stat().st_mtime <= settled:
                yield lambda name=f.name: _send(name)
        except FileNotFoundError:
            pass


def _send(name: str) -> None:
    try:
        with open(os.path.join(UPLOAD_FOLDER, name), 'rb') as f:
            data = f.read()
    except FileNotFoundError:
        return                          # removed a moment ago
    file_id, url = _upload(name, data)
    with closing(_conn()) as conn, conn:
        # If it was removed meanwhile, that mark stays and _delete_removed finishes the job.
        conn.execute('''INSERT INTO stored_photos (name, size, file_id, url) VALUES (?,?,?,?)
                        ON CONFLICT(name) DO UPDATE SET size=excluded.size,
                            file_id=excluded.file_id, url=excluded.url''',
                     (name, len(data), file_id, url))


def _delete_removed():
    with closing(_conn()) as conn:
        rows = conn.execute('SELECT name, file_id FROM stored_photos WHERE removed=1').fetchall()
    for row in rows:
        yield lambda row=row: _finish_removal(row['name'], row['file_id'])


def _finish_removal(name: str, file_id: str | None) -> None:
    if file_id:
        _delete(file_id)
    with closing(_conn()) as conn, conn:
        conn.execute('DELETE FROM stored_photos WHERE name=? AND removed=1', (name,))


# ── ImageKit ─────────────────────────────────────────────────────────────────

def _call(req, timeout: int) -> bytes:
    with urllib.request.urlopen(req, timeout=timeout, context=_TLS) as answer:
        return answer.read()


def _authorization() -> dict:
    return {'Authorization': 'Basic ' + base64.b64encode(f'{PRIVATE_KEY}:'.encode()).decode()}


def _upload(name: str, data: bytes) -> tuple[str, str]:
    boundary = 'mcq' + uuid.uuid4().hex
    fields = {'fileName': name, 'folder': FOLDER, 'isPrivateFile': 'true',
              # A repeated attempt replaces the first one instead of leaving a second file.
              'useUniqueFileName': 'false', 'overwriteFile': 'true'}
    body = b''.join(f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                    for key, value in fields.items())
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
             'Content-Type: application/octet-stream\r\n\r\n').encode() + data + f'\r\n--{boundary}--\r\n'.encode()
    answer = json.loads(_call(urllib.request.Request(UPLOAD_API, data=body, method='POST', headers={
        **_authorization(), 'Content-Type': f'multipart/form-data; boundary={boundary}'}), timeout=60))
    return answer['fileId'], answer['url']


def _download(url: str) -> bytes:
    """The original file. The signature stays the same for a week, so ImageKit's own
    cache can answer; the signed address never leaves this server."""
    if not url.startswith(ENDPOINT + '/'):
        raise ValueError('the photo is in another ImageKit account')
    address = url + '?tr=orig-true'         # without this ImageKit sends a smaller re-encoded copy
    expires = (int(time.time()) // WEEK + 2) * WEEK
    signature = hmac.new(PRIVATE_KEY.encode(), f'{address[len(ENDPOINT) + 1:]}{expires}'.encode(),
                         hashlib.sha1).hexdigest()
    return _call(f'{address}&ik-t={expires}&ik-s={signature}', timeout=20)


def _delete(file_id: str) -> None:
    try:
        _call(urllib.request.Request(FILES_API + file_id, headers=_authorization(), method='DELETE'), timeout=30)
    except urllib.error.HTTPError as e:
        if e.code != 404:                   # 404: already gone
            raise


def _reason(error) -> str:
    if isinstance(error, urllib.error.HTTPError):
        try:
            return f'{error.code} {error.read(300).decode(errors="replace")}'
        except OSError:
            return str(error.code)
    return f'{type(error).__name__}: {error}'
