"""Signing in through the MCQ Master App, and which shops a person may open.

Used on Render (server_settings.MASTER_SIGN_IN). Elsewhere the shop passwords on the
sign-in page work as always and nothing in this file runs.

People sign in once, in the MCQ Master App, with their own ID and password. When they
press MCQ RESTAURANT there, the Master App posts a signed ticket to /sso:

    base64url(JSON) + "." + base64url(HMAC-SHA256 of the first part)

    {"aud": "mcq-restaurant", "sub": "acct:1001", "name": "...",
     "super": false, "access": {"mirrabooka": "admin"},
     "iat": ..., "exp": iat + 60, "nonce": "..."}

A ticket works once and for one minute. The shop names in it are the codes in this
app's `stores` table. Somebody with one shop gets exactly the session that shop's
password used to give; a Super gets the owner's view of all shops. When somebody's
access changes in the Master App, it calls /sso/access-changed and that person's open
sessions here end.

Both sides need the same MCQ_RESTAURANT_SSO_SECRET (32+ characters).

This is kept in access.db, apart from the app's own database: bringing in the old
site's data must not change who may come in.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from urllib.parse import quote

from flask import (Blueprint, abort, jsonify, redirect, render_template, request,
                   session, url_for)

import server_settings
from server_settings import DATA_DIR, MASTER_SIGN_IN, MIN_SECRET

AUDIENCE = 'mcq-restaurant'
MAX_TICKET_LIFE = 120          # seconds; the Master App issues 60-second tickets
CLOCK_DRIFT = 30               # seconds the two servers' clocks may differ
WEBHOOK_WINDOW = 300           # seconds an access-changed call stays valid
FACE_ID_REFRESH = 7 * 86400    # Face ID needs a Master App sign-in at least weekly

# Level in the ticket -> the role name this app has always used.
ROLES = {'staff': 'user', 'kitchen': 'kitchen', 'admin': 'admin'}
SHOPS = ('mirrabooka', 'morley', 'subiaco')     # stores.code

MASTER_URL = (os.environ.get('MCQ_MASTER_URL')
              or 'https://mcq-supermarket.onrender.com').rstrip('/')

DB_PATH = os.path.join(DATA_DIR, 'access.db')

# The browser's own path rules: "//host" and "/\host" both leave the site.
_UNSAFE_NEXT = ('//', '/\\')

# Every other page needs a signed-in person.
OPEN_PAGES = {
    'static', 'login_page', 'logout', 'cron_daily_digest', 'cron_superadmin_digest',
    'access.sign_in', 'access.sign_in_page', 'access.access_changed',
    'webauthn.login_options', 'webauthn.login_verify',
}

access_bp = Blueprint('access', __name__)


class TicketError(Exception):
    """A ticket that must not be accepted. `code` picks the message shown."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


MESSAGES = {
    'not_ready': 'Sign-in from the MCQ Master App is not set up on this server yet.',
    'invalid': 'That sign-in link was not valid. Please open MCQ RESTAURANT from the MCQ Master App again.',
    'expired': 'That sign-in link has expired. Please open MCQ RESTAURANT from the MCQ Master App again.',
    'no_access': 'Your account has no restaurant access yet. Please ask a Super to add it.',
    'changed': 'Your access was changed. Please open MCQ RESTAURANT from the MCQ Master App again.',
}


# ── Storage ──────────────────────────────────────────────────────────────────

def init_access() -> None:
    with closing(_conn()) as conn, conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS used_tickets (
            nonce      TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS people (
            sub               TEXT PRIMARY KEY,
            name              TEXT NOT NULL DEFAULT '',
            is_super          INTEGER NOT NULL DEFAULT 0,
            access_json       TEXT NOT NULL DEFAULT '{}',
            ticket_iat        INTEGER NOT NULL DEFAULT 0,
            access_changed_at INTEGER NOT NULL DEFAULT 0
        )''')


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    return conn


def _stores() -> dict[str, dict]:
    """The app's own shops that are switched on, by code."""
    with closing(sqlite3.connect(server_settings.DB_PATH, timeout=20)) as conn:
        conn.row_factory = sqlite3.Row
        return {r['code']: dict(r) for r in conn.execute(
            'SELECT id, code, name FROM stores WHERE active=1 ORDER BY id')}


# ── Tickets ──────────────────────────────────────────────────────────────────

def _secret() -> bytes | None:
    value = os.environ.get('MCQ_RESTAURANT_SSO_SECRET', '')
    return value.encode() if len(value) >= MIN_SECRET else None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def clean_access(raw, is_super: bool = False) -> dict[str, str]:
    """{shop code: role}, keeping only shops and levels this app knows."""
    if is_super:
        return {code: 'admin' for code in SHOPS}
    if not isinstance(raw, dict):
        return {}
    return {code: ROLES[raw[code]] for code in SHOPS
            if isinstance(raw.get(code), str) and raw[code] in ROLES}


def read_ticket(ticket: str) -> dict:
    """Check a ticket and use it up. Returns {sub, name, is_super, access, iat}."""
    secret = _secret()
    if secret is None:
        raise TicketError('not_ready')
    body, _, signature = (ticket or '').partition('.')
    expected = _b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(signature.encode(), expected.encode()):
        raise TicketError('invalid')
    try:
        payload = json.loads(_unb64(body))
        iat, exp = int(payload['iat']), int(payload['exp'])
        sub, nonce = payload['sub'], payload['nonce']
    except (ValueError, KeyError, TypeError):
        raise TicketError('invalid') from None
    if (payload.get('aud') != AUDIENCE
            or not isinstance(sub, str) or not sub
            or not isinstance(nonce, str) or not 16 <= len(nonce) <= 128):
        raise TicketError('invalid')

    now = int(time.time())
    if exp <= now or iat > now + CLOCK_DRIFT or not 0 < exp - iat <= MAX_TICKET_LIFE:
        raise TicketError('expired')

    is_super = payload.get('super') is True
    access = clean_access(payload.get('access'), is_super)
    person = {'sub': sub, 'name': str(payload.get('name') or '')[:80],
              'is_super': is_super, 'access': access, 'iat': iat}

    with closing(_conn()) as conn, conn:
        conn.execute('DELETE FROM used_tickets WHERE expires_at < ?', (now - MAX_TICKET_LIFE,))
        if not conn.execute('INSERT OR IGNORE INTO used_tickets (nonce, expires_at) VALUES (?,?)',
                            (nonce, exp)).rowcount:
            raise TicketError('expired')
        row = conn.execute('SELECT access_changed_at FROM people WHERE sub=?', (sub,)).fetchone()
        # A ticket issued before (or in the same second as) an access change still
        # carries the old access. Pressing the tile again gets a fresh one.
        if row and iat <= row['access_changed_at']:
            raise TicketError('expired')
        if not access:
            raise TicketError('no_access')
        conn.execute('''INSERT INTO people (sub, name, is_super, access_json, ticket_iat)
                        VALUES (?,?,?,?,?)
                        ON CONFLICT(sub) DO UPDATE SET
                            name=excluded.name, is_super=excluded.is_super,
                            access_json=excluded.access_json, ticket_iat=excluded.ticket_iat''',
                     (sub, person['name'], int(is_super), json.dumps(access), iat))
    return person


def known_person(sub: str) -> dict | None:
    """Someone's last confirmed access, for Face ID. None when they have to come in
    through the Master App again: access changed, or not confirmed for a week."""
    with closing(_conn()) as conn:
        row = conn.execute('SELECT * FROM people WHERE sub=?', (sub or '',)).fetchone()
    if (row is None or row['ticket_iat'] <= row['access_changed_at']
            or row['ticket_iat'] < time.time() - FACE_ID_REFRESH):
        return None
    access = {s: r for s, r in json.loads(row['access_json']).items()
              if s in SHOPS and r in ROLES.values()}
    if not access:
        return None
    return {'sub': sub, 'name': row['name'], 'is_super': bool(row['is_super']),
            'access': access, 'iat': row['ticket_iat']}


# ── Sessions ─────────────────────────────────────────────────────────────────

def start_session(person: dict, store_code: str = '') -> None:
    """Sign a person in. `store_code`: the shop to open, if they have several."""
    now = datetime.now()
    session.clear()
    session.update({
        'user_id':       person['sub'],
        'user_name':     person['name'],
        'access':        person['access'],
        'ticket_iat':    person['iat'],
        'login_time':    now.strftime('%Y-%m-%d %H:%M'),
        'login_ts':      now.isoformat(timespec='seconds'),
        'last_activity': now.isoformat(timespec='seconds'),
    })
    session.permanent = True
    if person['is_super']:
        stores = _stores()
        session.update({
            'logged_in':  True,
            'role':       'super_admin',
            'branch':     'All Stores',
            'store_id':   next(iter(stores.values()))['id'] if stores else 1,
            'store_code': '',
            'view_store': 'all',
        })
    elif len(person['access']) == 1:
        open_shop(next(iter(person['access'])))
    elif store_code in person['access']:
        open_shop(store_code)
    # Otherwise they choose a shop first. Until then no page treats them as signed in,
    # because a page without a shop would quietly show the first one.


def open_shop(code: str) -> bool:
    """Put the session in one shop, with the role this person has there."""
    role = (session.get('access') or {}).get(code)
    store = _stores().get(code)
    if role is None or store is None:
        return False
    session.update({
        'logged_in':  True,
        'role':       role,
        'branch':     store['name'][4:] if store['name'].startswith('MCQ ') else store['name'],
        'store_id':   store['id'],
        'store_code': store['code'],
    })
    return True


def end_session(**reason):
    """Sign out and go to the sign-in page, which says why.

    The reason stays in the cookie too. An open page also loads data in the background,
    and that may be the first request to arrive here: nobody sees its answer."""
    session.clear()
    session['ended'] = reason
    return redirect(url_for('login_page', **reason))


def access_withdrawn() -> bool:
    """True when the signed-in person's access changed after they signed in."""
    with closing(_conn()) as conn:
        row = conn.execute('SELECT access_changed_at FROM people WHERE sub=?',
                           (session.get('user_id', ''),)).fetchone()
    return row is None or session.get('ticket_iat', 0) <= row['access_changed_at']


def landing_url() -> str:
    """The first page after signing in. Kitchen accounts go straight to the kitchen display."""
    if not session.get('logged_in'):
        return url_for('access.choose_shop')
    return url_for('orders.kitchen' if session.get('role') == 'kitchen' else 'dashboard')


def guard():
    """Runs before every page, after the session time-out."""
    page = request.endpoint
    if not MASTER_SIGN_IN or page is None or page in OPEN_PAGES:
        return None                             # page None: no such page, Flask answers 404
    if not session.get('user_id'):
        here = request.full_path.rstrip('?') if request.method in ('GET', 'HEAD') else None
        return redirect(url_for('login_page', next=here if here != '/' else None))
    if access_withdrawn():
        return end_session(problem='changed')
    if not session.get('logged_in') and page != 'access.choose_shop':
        return redirect(url_for('access.choose_shop', next=request.full_path.rstrip('?')
                                if request.method in ('GET', 'HEAD') else None))
    return None


def sign_in_url(next_page: str | None = None) -> str:
    """The Master App page that signs people in here and, if asked, opens a page."""
    page = _safe_next(next_page or '')
    return f'{MASTER_URL}/go/restaurant' + (f'?next={quote(page)}' if page else '')


def _safe_next(value: str) -> str:
    """A path inside this app, or '' for anything that could lead elsewhere."""
    value = (value or '').strip()
    if (not value.startswith('/') or value.startswith(_UNSAFE_NEXT)
            or any(ord(c) < 32 for c in value)):
        return ''
    return value


def login_page():
    """The sign-in page on Render: one button, to the Master App."""
    notice = None
    why = {**session.get('ended', {}), **request.args}
    if why.get('timeout') == 'idle':
        notice = 'You were signed out after 60 minutes of inactivity. Please sign in again.'
    elif why.get('timeout') == 'session':
        notice = 'Your 8-hour session expired. Please sign in again.'
    # After a time-out the Master App has to ask for the password too. Otherwise the
    # next person to pick up a shared iPad would be signed in as the last one.
    where = signed_out_url() if notice else sign_in_url(why.get('next'))
    return render_template('login_master.html', notice=notice, sign_in_url=where,
                           error=MESSAGES.get(why.get('problem')))


def signed_out_url() -> str:
    return f'{MASTER_URL}/#signout'


# ── Pages ────────────────────────────────────────────────────────────────────

@access_bp.route('/sso', methods=['POST'])
def sign_in():
    if not MASTER_SIGN_IN:
        abort(404)
    try:
        person = read_ticket(request.form.get('ticket', ''))
    except TicketError as e:
        session.clear()
        return redirect(url_for('login_page', problem=e.code), code=303)
    start_session(person)
    page = _safe_next(request.form.get('next', ''))
    if not session.get('logged_in'):
        return redirect(url_for('access.choose_shop', next=page or None), code=303)
    return redirect(page or landing_url(), code=303)


@access_bp.route('/sso', methods=['GET'])
def sign_in_page():
    return redirect(url_for('login_page'))


@access_bp.route('/choose-shop', methods=['GET', 'POST'])
def choose_shop():
    """For people with more than one shop who are not a Super: which one to work in."""
    if not MASTER_SIGN_IN:
        abort(404)
    page = _safe_next(request.values.get('next', ''))
    if session.get('role') == 'super_admin':        # has the shop list in the top bar
        return redirect(url_for('dashboard'))
    if request.method == 'POST':
        if not open_shop(request.form.get('shop', '')):
            abort(403)
        return redirect(page or landing_url(), code=303)
    access, stores = session['access'], _stores()
    return render_template('choose_shop.html', next_page=page,
                           shops=[stores[code] for code in access if code in stores])


@access_bp.route('/sso/access-changed', methods=['POST'])
def access_changed():
    """The Master App says somebody's access, role or password changed."""
    secret = _secret()
    if secret is None:
        return jsonify(ok=False, error='not configured'), 503
    stamp = request.headers.get('X-MCQ-Timestamp', '')
    body = request.get_data()
    expected = hmac.new(secret, stamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
    sent = request.headers.get('X-MCQ-Signature', '')
    if (not hmac.compare_digest(sent.encode(), expected.encode())
            or not stamp.isascii() or not stamp.isdigit()
            or abs(time.time() - int(stamp)) > WEBHOOK_WINDOW):
        return jsonify(ok=False, error='unauthorized'), 401
    data = request.get_json(silent=True)
    sub = data.get('sub') if isinstance(data, dict) else None
    if not isinstance(sub, str) or not sub:
        return jsonify(ok=False, error='sub is required'), 400
    # The same notice can arrive more than once, and out of order.
    with closing(_conn()) as conn, conn:
        conn.execute('''INSERT INTO people (sub, access_changed_at) VALUES (?,?)
                        ON CONFLICT(sub) DO UPDATE SET access_changed_at=excluded.access_changed_at
                        WHERE excluded.access_changed_at > people.access_changed_at''',
                     (sub, int(stamp)))
    return jsonify(ok=True)
