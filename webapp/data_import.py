"""Bring in the old site's data: one database file, uploaded by a Super.

The file replaces everything in this app's database. A copy of what was there is kept
in the data folder first. Photos are not in the database and are not brought over, so
old records show "photo missing".

Who may sign in (access.db) and where the photos are (photos.db) stay as they are.
"""
from __future__ import annotations

import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for

from server_settings import DATA_DIR, DB_PATH, MASTER_SIGN_IN

BACKUPS = os.path.join(DATA_DIR, 'backups')
KEEP_BACKUPS = 3
NEEDED = {'checklist_sessions', 'checklist_tasks', 'temp_sessions'}     # in every version of this app

data_import_bp = Blueprint('data_import', __name__)


class NotUsable(Exception):
    """The uploaded file cannot be used; the message says why."""


@data_import_bp.route('/super/import-data', methods=['GET', 'POST'])
def import_data():
    if not MASTER_SIGN_IN:          # only the new site has something to bring in
        abort(404)
    if session.get('role') != 'super_admin':
        return render_template('access_denied.html'), 403
    if request.method == 'POST':
        upload = request.files.get('database')
        if request.form.get('confirm', '').strip().upper() != 'REPLACE':
            flash('Nothing was changed: please type REPLACE to confirm.', 'warning')
        elif not upload or not upload.filename:
            flash('Nothing was changed: please choose the database file.', 'warning')
        else:
            arrived = os.path.join(DATA_DIR, f'import-{uuid.uuid4().hex}.tmp')
            try:
                upload.save(arrived)
                _check(arrived)
                _replace_database(arrived, emails_off=bool(request.form.get('emails_off')))
            except NotUsable as e:
                flash(f'Nothing was changed: {e}', 'danger')
            else:
                flash('The data was brought in.', 'success')
            finally:
                for leftover in (arrived, arrived + '-wal', arrived + '-shm', arrived + '-journal'):
                    if os.path.exists(leftover):
                        os.remove(leftover)
        return redirect(url_for('data_import.import_data'), code=303)
    return render_template('import_data.html', contents=_contents())


def _check(path: str) -> None:
    with open(path, 'rb') as f:
        if f.read(16) != b'SQLite format 3\x00':
            raise NotUsable('this is not a database file.')
    try:
        with closing(sqlite3.connect(path)) as conn:
            if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise NotUsable('the file is damaged. Please download it again.')
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError:
        raise NotUsable('the file is damaged. Please download it again.') from None
    if not NEEDED <= tables:
        raise NotUsable('this database belongs to another app.')


def _replace_database(path: str, emails_off: bool) -> None:
    from app import prepare_database    # app imports this module first

    os.makedirs(BACKUPS, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as live:
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        with closing(sqlite3.connect(os.path.join(BACKUPS, f'before-import-{stamp}.db'))) as copy:
            live.backup(copy)
        # In one step for everybody else: they see the old data until the new is complete.
        with closing(sqlite3.connect(path)) as new:
            new.backup(live)
    for old in sorted(os.listdir(BACKUPS))[:-KEEP_BACKUPS]:
        os.remove(os.path.join(BACKUPS, old))

    prepare_database()

    with closing(sqlite3.connect(DB_PATH, timeout=30)) as live, live:
        # Face IDs only work on the site where they were made.
        live.execute('DELETE FROM webauthn_credentials')
        # Links in emails have to open this site.
        live.execute('UPDATE email_settings SET base_url=?', (request.url_root.rstrip('/'),))
        if emails_off:
            live.execute('UPDATE email_settings SET enabled=0')


def _contents() -> list[dict]:
    """What is in the database now, so that a Super can see which data this site has."""
    with closing(sqlite3.connect(DB_PATH, timeout=30)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute('''
            SELECT s.name, COUNT(c.id) AS checklists, MAX(c.date) AS newest
            FROM stores s LEFT JOIN checklist_sessions c ON c.store_id=s.id
            WHERE s.active=1 GROUP BY s.id ORDER BY s.id''')]
