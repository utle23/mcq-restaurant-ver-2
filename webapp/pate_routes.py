"""Pâté records — the two paper forms "Pâté Receiving Record" and
"Pâté Defrosting Record" as store-scoped web logs.

* Receiving (/pate/receiving) — one row per batch received from another store
  or the production kitchen. Acceptance checks are evaluated on save: a batch
  that fails a check cannot be saved as "Accept"; it must be Rejected or put on
  Hold with an action recorded, and the manager is notified.
* Defrosting (/pate/defrost) — one row per batch, filled in three stages:
  1. moved from freezer to fridge (freezer + fridge temp, fridge ID, use-by),
  2. check before first use (centre + outer temp, no frozen centre, covered,
     within use-by) — the result is computed, never typed,
  3. end-of-day balance + action (all used / keep refrigerated / discard).

Both pages work by week (Mon–Sun), carry a weekly manager verification and
export a PDF laid out like the paper form. Every row stores the Perth time it
was entered, so an entry made on a later day is flagged as a late entry
("Record checks at the time … Do not backfill").
"""
from flask import (Blueprint, render_template, request, redirect, url_for,
                   session, flash, send_file)
import sqlite3
from datetime import datetime, date, timedelta
from functools import wraps

from store_scope import current_store_id, store_guard_clause, perth_today, perth_now

try:
    import email_service
except Exception:
    email_service = None

pate_bp = Blueprint('pate', __name__, url_prefix='/pate')
DB_PATH = None

CHILLED_MAX = 5.0          # chilled pâté on receipt / thawed pâté before use / fridge
FROZEN_ADVISORY = -15.0    # frozen reading above this → "verify against supplier spec"
PRODUCTION_KITCHEN = 'Production kitchen'

PKG_CHECKS = [
    ('pkg_intact',       'Intact, clean packaging'),
    ('pkg_batch',        'Batch identification'),
    ('pkg_use_by',       'Use-by date'),
    ('pkg_instructions', 'Post-thaw / opening instructions'),
]
DEFROST_CHECKS = [
    ('no_frozen_centre', 'No frozen centre'),
    ('covered',          'Covered & protected from contamination'),
    ('within_use_by',    'Within confirmed use-by'),
]
METHODS = {
    'probe':   'Probe (core)',
    'between': 'Between packs (estimate)',
}
DECISIONS = {'accept': 'Accept', 'reject': 'Reject', 'hold': 'Hold'}
EOD_ACTIONS = {
    'all_used': 'All used',
    'keep':     'Keep refrigerated within use-by',
    'discard':  'Discard',
}

RECEIVING_NOTES = [
    ('Acceptance checks',
     'Chilled pâté: ≤5°C under this procedure. Frozen pâté: frozen solid with no signs of '
     'thawing; check against the supplier’s specified frozen delivery conditions. Confirm '
     'intact, clean packaging; batch identification; use-by date; and any post-thaw / opening '
     'instructions. Do not judge food temperature by the vehicle or fridge display alone.'),
    ('Measurement',
     'Use a clean, sanitised probe with a method suitable for the packaging and frozen / chilled '
     'condition. Record the actual reading. If the reading is only an estimate between packs, '
     'identify the method and seek further verification if needed. Retain the original label '
     'and transfer details.'),
    ('If checks fail',
     'Do not release the batch for use. Reject or isolate it, notify the manager / Food Safety '
     'Supervisor and record the reason and action. Assess temperature history where needed; '
     'discard if safety cannot be demonstrated. Store accepted pâté promptly in the appropriate '
     'fridge or freezer. Start a separate defrosting record when thawing begins.'),
]
DEFROST_NOTES = [
    ('Pass criteria',
     'Cooked pâté thawed in a fridge at ≤5°C; no frozen centre; both centre and thawed outer '
     'portion at ≤5°C (record the highest reading); covered, protected from contamination and '
     'within its confirmed use-by period. Freezer temperature or time alone does not establish '
     'a pass.'),
    ('Labelling and use-by',
     'Retain the original label / lot number. Label with batch ID, thawing start time, opening '
     'time and use-by date according to supplier instructions or a validated procedure. Do not '
     'assume a standard shelf life after thawing.'),
    ('End of day',
     'Record tubs remaining and action: all used / keep refrigerated within use-by / discard. '
     'If checks fail or temperature history is unknown, isolate and notify the manager; record '
     'action in the end-of-day column or incident record.'),
]


# ── Helpers ──────────────────────────────────────────────────────────────────

def _get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def _is_admin():
    return session.get('role') in ('admin', 'super_admin')


def _login_required(f):
    @wraps(f)
    def d(*a, **kw):
        if not session.get('logged_in'):
            return redirect(url_for('login_page'))
        return f(*a, **kw)
    return d


def _admin_required(f):
    @wraps(f)
    def d(*a, **kw):
        if not session.get('logged_in'):
            return redirect(url_for('login_page'))
        if session.get('role') not in ('admin', 'super_admin'):
            return render_template('access_denied.html'), 403
        return f(*a, **kw)
    return d


def _f(name):
    """Float from the form, or None when blank / not a number."""
    raw = (request.form.get(name) or '').strip().replace(',', '.')
    if raw == '':
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _i(name):
    raw = (request.form.get(name) or '').strip()
    if raw == '':
        return None
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return None


def _s(name, default=''):
    return (request.form.get(name) or '').strip() or default


def _cb(name):
    return 1 if request.form.get(name) in ('1', 'on', 'yes', 'true') else 0


def _now_stamp():
    return perth_now().strftime('%Y-%m-%d %H:%M:%S')


def _week_start(raw=None):
    """Monday of the week containing `raw` (ISO date) — or of today."""
    try:
        d = datetime.strptime((raw or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        d = perth_today()
    return d - timedelta(days=d.weekday())


def _store_name(conn, sid):
    row = conn.execute('SELECT name FROM stores WHERE id=?', (sid,)).fetchone()
    return (row['name'] if row else '') or 'MCQ Cafe'


def _sending_options(conn, sid):
    rows = conn.execute(
        'SELECT name FROM stores WHERE active=1 AND id<>? ORDER BY id', (sid,)).fetchall()
    return [r['name'] for r in rows] + [PRODUCTION_KITCHEN]


def _staff(conn, sid):
    try:
        return [r['name'] for r in conn.execute(
            'SELECT name FROM staff_members WHERE active=1 AND store_id=? ORDER BY name',
            (sid,)).fetchall()]
    except Exception:
        return []


def _verification(conn, sid, form, ws):
    row = conn.execute(
        'SELECT * FROM pate_verifications WHERE store_id=? AND form=? AND week_start=?',
        (sid, form, ws.isoformat())).fetchone()
    return dict(row) if row else None


def _notify(subject, lines, link_path, actor):
    if not email_service:
        return
    try:
        email_service.send_notification('temperature', subject=subject, lines=lines,
                                        link_path=link_path, actor=actor)
    except Exception:
        pass


def _fmt_t(v):
    return '' if v is None else f'{v:g}'


def _late(entered_at, record_date):
    """True when the row was typed in on a later day than the date it records."""
    return bool(entered_at and record_date and entered_at[:10] > record_date)


def init_pate_tables(db_path):
    global DB_PATH
    DB_PATH = db_path
    with _get_db() as conn:
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS pate_receipts (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                store_id         INTEGER NOT NULL DEFAULT 1,
                batch_id         TEXT NOT NULL DEFAULT '',
                sending_store    TEXT NOT NULL DEFAULT '',
                quantity         INTEGER,
                received_on      TEXT NOT NULL DEFAULT '',
                received_time    TEXT NOT NULL DEFAULT '',
                condition        TEXT NOT NULL DEFAULT 'frozen',   -- frozen | chilled
                frozen_solid     INTEGER NOT NULL DEFAULT 0,
                temp_c           REAL,
                temp_method      TEXT NOT NULL DEFAULT 'probe',    -- probe | between
                pkg_intact       INTEGER NOT NULL DEFAULT 0,
                pkg_batch        INTEGER NOT NULL DEFAULT 0,
                pkg_use_by       INTEGER NOT NULL DEFAULT 0,
                pkg_instructions INTEGER NOT NULL DEFAULT 0,
                use_by_date      TEXT NOT NULL DEFAULT '',
                decision         TEXT NOT NULL DEFAULT 'accept',   -- accept | reject | hold
                action           TEXT NOT NULL DEFAULT '',
                receiver         TEXT NOT NULL DEFAULT '',
                entered_at       TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS pate_defrosts (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                store_id         INTEGER NOT NULL DEFAULT 1,
                receipt_id       INTEGER REFERENCES pate_receipts(id) ON DELETE SET NULL,
                batch_id         TEXT NOT NULL DEFAULT '',
                fridge_id        TEXT NOT NULL DEFAULT '',
                moved_on         TEXT NOT NULL DEFAULT '',
                moved_time       TEXT NOT NULL DEFAULT '',
                quantity         INTEGER,
                freezer_temp     REAL,
                fridge_temp      REAL,
                use_by_date      TEXT NOT NULL DEFAULT '',
                moved_by         TEXT NOT NULL DEFAULT '',
                moved_entered_at TEXT NOT NULL DEFAULT '',
                used_on          TEXT NOT NULL DEFAULT '',
                used_time        TEXT NOT NULL DEFAULT '',
                centre_temp      REAL,
                outer_temp       REAL,
                no_frozen_centre INTEGER NOT NULL DEFAULT 0,
                covered          INTEGER NOT NULL DEFAULT 0,
                within_use_by    INTEGER NOT NULL DEFAULT 0,
                check_result     TEXT NOT NULL DEFAULT '',          -- '' | pass | fail
                check_action     TEXT NOT NULL DEFAULT '',
                checked_by       TEXT NOT NULL DEFAULT '',
                check_entered_at TEXT NOT NULL DEFAULT '',
                eod_on           TEXT NOT NULL DEFAULT '',
                eod_balance      INTEGER,
                eod_action       TEXT NOT NULL DEFAULT '',          -- '' | all_used | keep | discard
                eod_note         TEXT NOT NULL DEFAULT '',
                eod_by           TEXT NOT NULL DEFAULT '',
                eod_entered_at   TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS pate_verifications (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                store_id    INTEGER NOT NULL DEFAULT 1,
                form        TEXT NOT NULL,                          -- receiving | defrost
                week_start  TEXT NOT NULL,
                manager     TEXT NOT NULL DEFAULT '',
                verified_on TEXT NOT NULL DEFAULT '',
                entered_at  TEXT NOT NULL DEFAULT '',
                UNIQUE(store_id, form, week_start)
            );
            CREATE INDEX IF NOT EXISTS idx_pate_receipts_store_date
                ON pate_receipts(store_id, received_on);
            CREATE INDEX IF NOT EXISTS idx_pate_defrosts_store_date
                ON pate_defrosts(store_id, moved_on);
        ''')


# ── Rules ────────────────────────────────────────────────────────────────────

def receipt_failures(r):
    """Reasons a received batch fails the acceptance checks (empty = passes)."""
    out = []
    if r.get('temp_c') is None:
        out.append('No temperature reading recorded')
    if r.get('condition') == 'chilled':
        if r.get('temp_c') is not None and r['temp_c'] > CHILLED_MAX:
            out.append(f'Chilled pâté at {r["temp_c"]:g}°C (must be ≤{CHILLED_MAX:g}°C)')
    elif not r.get('frozen_solid'):
        out.append('Not frozen solid / signs of thawing')
    for key, label in PKG_CHECKS:
        if not r.get(key):
            out.append(f'{label} — not confirmed')
    return out


def receipt_advisory(r):
    """Non-blocking note: frozen reading warmer than the usual freezer range."""
    if (r.get('condition') == 'frozen' and r.get('temp_c') is not None
            and r['temp_c'] > FROZEN_ADVISORY):
        return (f'Frozen reading {r["temp_c"]:g}°C is above {FROZEN_ADVISORY:g}°C — '
                'check against the supplier’s frozen delivery conditions.')
    return ''


def defrost_failures(r):
    """Reasons a thawed batch fails the before-use pass criteria."""
    out = []
    ft = r.get('fridge_temp')
    if ft is None:
        out.append('Fridge temperature not recorded')
    elif ft > CHILLED_MAX:
        out.append(f'Fridge at {ft:g}°C (must thaw in a fridge ≤{CHILLED_MAX:g}°C)')
    for key, label in (('centre_temp', 'Centre'), ('outer_temp', 'Outer portion')):
        v = r.get(key)
        if v is None:
            out.append(f'{label} temperature not recorded')
        elif v > CHILLED_MAX:
            out.append(f'{label} at {v:g}°C (must be ≤{CHILLED_MAX:g}°C)')
    for key, label in DEFROST_CHECKS:
        if not r.get(key):
            out.append(f'{label} — not confirmed')
    return out


def defrost_status(r):
    """thawing → (check) → in_use | failed → (end of day) → closed."""
    if r.get('eod_action') in ('all_used', 'discard'):
        return 'closed'
    if r.get('check_result') == 'fail':
        return 'failed'
    if r.get('check_result') == 'pass':
        return 'in_use'
    return 'thawing'


def _highest(r):
    vals = [v for v in (r.get('centre_temp'), r.get('outer_temp')) if v is not None]
    return max(vals) if vals else None


def _decorate_receipt(r):
    r['failures'] = receipt_failures(r)
    r['advisory'] = receipt_advisory(r)
    r['pkg_missing'] = [label for key, label in PKG_CHECKS if not r.get(key)]
    r['late'] = _late(r.get('entered_at'), r.get('received_on'))
    return r


def _decorate_defrost(r):
    r['status'] = defrost_status(r)
    r['highest'] = _highest(r)
    r['fridge_bad'] = r.get('fridge_temp') is not None and r['fridge_temp'] > CHILLED_MAX
    r['late'] = (_late(r.get('moved_entered_at'), r.get('moved_on'))
                 or _late(r.get('check_entered_at'), r.get('used_on')))
    return r


# ── Pages ────────────────────────────────────────────────────────────────────

@pate_bp.route('/')
@_login_required
def pate_home():
    return redirect(url_for('pate.receiving'))


def _week_ctx(ws):
    we = ws + timedelta(days=6)
    return dict(week_start=ws.isoformat(), week_end=we.isoformat(),
                prev_week=(ws - timedelta(days=7)).isoformat(),
                next_week=(ws + timedelta(days=7)).isoformat(),
                this_week=_week_start().isoformat(),
                week_label=f'{ws.strftime("%d/%m/%Y")} – {we.strftime("%d/%m/%Y")}')


def _receipts_for_week(conn, sid, ws):
    we = ws + timedelta(days=6)
    rows = conn.execute(
        '''SELECT r.*, (SELECT COUNT(*) FROM pate_defrosts d WHERE d.receipt_id=r.id) AS defrost_count
           FROM pate_receipts r
           WHERE r.store_id=? AND r.received_on BETWEEN ? AND ?
           ORDER BY r.received_on, r.received_time, r.id''',
        (sid, ws.isoformat(), we.isoformat())).fetchall()
    return [_decorate_receipt(dict(r)) for r in rows]


def _defrosts_for_week(conn, sid, ws):
    we = ws + timedelta(days=6)
    rows = conn.execute(
        '''SELECT * FROM pate_defrosts
           WHERE store_id=? AND moved_on BETWEEN ? AND ?
           ORDER BY moved_on, moved_time, id''',
        (sid, ws.isoformat(), we.isoformat())).fetchall()
    return [_decorate_defrost(dict(r)) for r in rows]


@pate_bp.route('/receiving')
@_login_required
def receiving():
    sid = current_store_id()
    ws = _week_start(request.args.get('week'))
    with _get_db() as conn:
        rows = _receipts_for_week(conn, sid, ws)
        ctx = dict(
            rows=rows,
            store_name=_store_name(conn, sid),
            sending_options=_sending_options(conn, sid),
            staff=_staff(conn, sid),
            verification=_verification(conn, sid, 'receiving', ws),
        )
    return render_template('pate_receiving.html', tab='receiving',
        notes=RECEIVING_NOTES, pkg_checks=PKG_CHECKS, methods=METHODS,
        decisions=DECISIONS, chilled_max=CHILLED_MAX, frozen_advisory=FROZEN_ADVISORY,
        today=perth_today().isoformat(), now_time=perth_now().strftime('%H:%M'),
        is_admin=_is_admin(), **ctx, **_week_ctx(ws))


@pate_bp.route('/defrost')
@_login_required
def defrost():
    sid = current_store_id()
    ws = _week_start(request.args.get('week'))
    with _get_db() as conn:
        rows = _defrosts_for_week(conn, sid, ws)
        # Batches still open from earlier weeks stay on screen until closed.
        open_rows = [_decorate_defrost(dict(r)) for r in conn.execute(
            '''SELECT * FROM pate_defrosts
               WHERE store_id=? AND eod_action NOT IN ('all_used','discard')
               ORDER BY moved_on, moved_time, id''', (sid,)).fetchall()]
        # Accepted frozen receipts not yet linked to a defrost record.
        ready = [dict(r) for r in conn.execute(
            '''SELECT r.* FROM pate_receipts r
               WHERE r.store_id=? AND r.decision='accept'
                 AND NOT EXISTS (SELECT 1 FROM pate_defrosts d WHERE d.receipt_id=r.id)
                 AND r.received_on >= ?
               ORDER BY r.received_on DESC, r.id DESC''',
            (sid, (perth_today() - timedelta(days=60)).isoformat())).fetchall()]
        prefill = None
        rid = request.args.get('from_receipt', type=int)
        if rid:
            row = conn.execute('SELECT * FROM pate_receipts WHERE id=? AND store_id=?',
                               (rid, sid)).fetchone()
            prefill = dict(row) if row else None
        ctx = dict(
            rows=rows, open_rows=open_rows, ready=ready, prefill=prefill,
            store_name=_store_name(conn, sid),
            staff=_staff(conn, sid),
            verification=_verification(conn, sid, 'defrost', ws),
        )
    return render_template('pate_defrost.html', tab='defrost',
        notes=DEFROST_NOTES, defrost_checks=DEFROST_CHECKS, eod_actions=EOD_ACTIONS,
        chilled_max=CHILLED_MAX,
        today=perth_today().isoformat(), now_time=perth_now().strftime('%H:%M'),
        is_admin=_is_admin(), **ctx, **_week_ctx(ws))


# ── Receiving: write ─────────────────────────────────────────────────────────

def _receipt_form():
    cond = 'chilled' if _s('condition') == 'chilled' else 'frozen'
    method = _s('temp_method', 'probe')
    decision = _s('decision')
    return dict(
        batch_id=_s('batch_id'),
        sending_store=_s('sending_store'),
        quantity=_i('quantity'),
        received_on=_s('received_on', perth_today().isoformat()),
        received_time=_s('received_time'),
        condition=cond,
        frozen_solid=_cb('frozen_solid') if cond == 'frozen' else 0,
        temp_c=_f('temp_c'),
        temp_method=method if method in METHODS else 'probe',
        pkg_intact=_cb('pkg_intact'), pkg_batch=_cb('pkg_batch'),
        pkg_use_by=_cb('pkg_use_by'), pkg_instructions=_cb('pkg_instructions'),
        use_by_date=_s('use_by_date'),
        decision=decision if decision in DECISIONS else '',
        action=_s('action_text'),
        receiver=_s('receiver'),
    )


def _receipt_problem(v):
    """Server-side guard mirroring the form's own checks. Returns an error or ''."""
    if not v['batch_id']:
        return 'Enter the batch ID.'
    if v['temp_c'] is None:
        return 'Enter the actual temperature reading on receipt.'
    if not v['decision']:
        return 'Choose Accept, Hold or Reject.'
    fails = receipt_failures(v)
    if fails and v['decision'] == 'accept':
        return ('Checks failed — this batch cannot be accepted: ' + '; '.join(fails)
                + '. Choose Reject or Hold and record the action.')
    if v['decision'] in ('reject', 'hold') and not v['action']:
        return 'Record the reason and action for a rejected / held batch.'
    if not v['receiver']:
        return 'Enter the receiver initials.'
    return ''


def _notify_receipt(v, store_name):
    fails = receipt_failures(v)
    if v['decision'] == 'accept' and not fails:
        return
    _notify(
        f'⚠️ Pâté batch {v["decision"].upper()} — {v["batch_id"]} ({store_name})',
        [f'Batch: {v["batch_id"]}  ·  From: {v["sending_store"] or "-"}',
         f'Quantity: {v["quantity"] if v["quantity"] is not None else "-"} tubs',
         f'Received: {v["received_on"]} {v["received_time"]}'.strip(),
         f'Condition: {v["condition"]}  ·  Temp: {_fmt_t(v["temp_c"])}°C '
         f'({METHODS.get(v["temp_method"], v["temp_method"])})',
         'Failed checks: ' + ('; '.join(fails) if fails else 'none'),
         f'Decision: {DECISIONS[v["decision"]]}',
         f'Action: {v["action"] or "-"}'],
        link_path='/pate/receiving', actor=v['receiver'])


@pate_bp.route('/receiving/add', methods=['POST'])
@_login_required
def receiving_add():
    v = _receipt_form()
    ws = _week_start(v['received_on']).isoformat()
    err = _receipt_problem(v)
    if err:
        flash(err, 'danger')
        return redirect(url_for('pate.receiving', week=ws))
    sid = current_store_id()
    with _get_db() as conn:
        conn.execute('''INSERT INTO pate_receipts
            (store_id, batch_id, sending_store, quantity, received_on, received_time,
             condition, frozen_solid, temp_c, temp_method, pkg_intact, pkg_batch,
             pkg_use_by, pkg_instructions, use_by_date, decision, action, receiver, entered_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (sid, v['batch_id'], v['sending_store'], v['quantity'], v['received_on'],
             v['received_time'], v['condition'], v['frozen_solid'], v['temp_c'],
             v['temp_method'], v['pkg_intact'], v['pkg_batch'], v['pkg_use_by'],
             v['pkg_instructions'], v['use_by_date'], v['decision'], v['action'],
             v['receiver'], _now_stamp()))
        store_name = _store_name(conn, sid)
    _notify_receipt(v, store_name)
    flash(f'Batch {v["batch_id"]} recorded — {DECISIONS[v["decision"]]}.', 'success')
    return redirect(url_for('pate.receiving', week=ws, saved=1))


@pate_bp.route('/receiving/<int:rid>/edit', methods=['POST'])
@_admin_required
def receiving_edit(rid):
    v = _receipt_form()
    ws = _week_start(v['received_on']).isoformat()
    err = _receipt_problem(v)
    if err:
        flash(err, 'danger')
        return redirect(url_for('pate.receiving', week=ws))
    guard, gp = store_guard_clause()
    with _get_db() as conn:
        conn.execute(f'''UPDATE pate_receipts SET
            batch_id=?, sending_store=?, quantity=?, received_on=?, received_time=?,
            condition=?, frozen_solid=?, temp_c=?, temp_method=?, pkg_intact=?, pkg_batch=?,
            pkg_use_by=?, pkg_instructions=?, use_by_date=?, decision=?, action=?, receiver=?
            WHERE id=? AND {guard}''',
            [v['batch_id'], v['sending_store'], v['quantity'], v['received_on'],
             v['received_time'], v['condition'], v['frozen_solid'], v['temp_c'],
             v['temp_method'], v['pkg_intact'], v['pkg_batch'], v['pkg_use_by'],
             v['pkg_instructions'], v['use_by_date'], v['decision'], v['action'],
             v['receiver'], rid] + gp)
    flash('Receiving row updated.', 'success')
    return redirect(url_for('pate.receiving', week=ws))


@pate_bp.route('/receiving/<int:rid>/delete', methods=['POST'])
@_admin_required
def receiving_delete(rid):
    guard, gp = store_guard_clause()
    with _get_db() as conn:
        row = conn.execute(f'SELECT received_on FROM pate_receipts WHERE id=? AND {guard}',
                           [rid] + gp).fetchone()
        conn.execute(f'DELETE FROM pate_receipts WHERE id=? AND {guard}', [rid] + gp)
    ws = _week_start(row['received_on'] if row else None).isoformat()
    return redirect(url_for('pate.receiving', week=ws))


# ── Defrosting: write ────────────────────────────────────────────────────────

def _own_defrost(conn, did):
    guard, gp = store_guard_clause()
    row = conn.execute(f'SELECT * FROM pate_defrosts WHERE id=? AND {guard}',
                       [did] + gp).fetchone()
    return dict(row) if row else None


def _stage1_form():
    return dict(
        batch_id=_s('batch_id'), fridge_id=_s('fridge_id'),
        moved_on=_s('moved_on', perth_today().isoformat()), moved_time=_s('moved_time'),
        quantity=_i('quantity'), freezer_temp=_f('freezer_temp'), fridge_temp=_f('fridge_temp'),
        use_by_date=_s('use_by_date'), moved_by=_s('moved_by'),
    )


@pate_bp.route('/defrost/add', methods=['POST'])
@_login_required
def defrost_add():
    v = _stage1_form()
    ws = _week_start(v['moved_on']).isoformat()
    if not v['batch_id'] or v['fridge_temp'] is None or not v['moved_by']:
        flash('Enter the batch ID, the fridge temperature and staff initials.', 'danger')
        return redirect(url_for('pate.defrost', week=ws))
    sid = current_store_id()
    receipt_id = request.form.get('receipt_id', type=int)
    with _get_db() as conn:
        if receipt_id and not conn.execute(
                'SELECT 1 FROM pate_receipts WHERE id=? AND store_id=?',
                (receipt_id, sid)).fetchone():
            receipt_id = None
        conn.execute('''INSERT INTO pate_defrosts
            (store_id, receipt_id, batch_id, fridge_id, moved_on, moved_time, quantity,
             freezer_temp, fridge_temp, use_by_date, moved_by, moved_entered_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
            (sid, receipt_id, v['batch_id'], v['fridge_id'], v['moved_on'], v['moved_time'],
             v['quantity'], v['freezer_temp'], v['fridge_temp'], v['use_by_date'],
             v['moved_by'], _now_stamp()))
        store_name = _store_name(conn, sid)
    if v['fridge_temp'] > CHILLED_MAX:
        _notify(f'⚠️ Pâté thawing in a warm fridge — {v["batch_id"]} ({store_name})',
                [f'Batch: {v["batch_id"]}  ·  Fridge: {v["fridge_id"] or "-"}',
                 f'Fridge temp: {v["fridge_temp"]:g}°C (must be ≤{CHILLED_MAX:g}°C)',
                 f'Moved to fridge: {v["moved_on"]} {v["moved_time"]}'.strip()],
                link_path='/pate/defrost', actor=v['moved_by'])
        flash(f'Fridge is at {v["fridge_temp"]:g}°C — above {CHILLED_MAX:g}°C. '
              'Move the pâté to a fridge at ≤5°C and tell the manager.', 'warning')
    else:
        flash(f'Batch {v["batch_id"]} moved to the fridge — check it before first use.', 'success')
    return redirect(url_for('pate.defrost', week=ws, saved=1))


@pate_bp.route('/defrost/<int:did>/check', methods=['POST'])
@_login_required
def defrost_check(did):
    with _get_db() as conn:
        rec = _own_defrost(conn, did)
        if not rec:
            return redirect(url_for('pate.defrost'))
        ws = _week_start(rec['moved_on']).isoformat()
        v = dict(
            used_on=_s('used_on', perth_today().isoformat()), used_time=_s('used_time'),
            centre_temp=_f('centre_temp'), outer_temp=_f('outer_temp'),
            no_frozen_centre=_cb('no_frozen_centre'), covered=_cb('covered'),
            within_use_by=_cb('within_use_by'),
            check_action=_s('check_action'), checked_by=_s('checked_by'),
        )
        if v['centre_temp'] is None or v['outer_temp'] is None or not v['checked_by']:
            flash('Enter both the centre and outer temperature and staff initials.', 'danger')
            return redirect(url_for('pate.defrost', week=ws))
        fails = defrost_failures({**rec, **v})
        if fails and not v['check_action']:
            flash('This batch fails the check: ' + '; '.join(fails)
                  + '. Isolate it, notify the manager and record the action.', 'danger')
            return redirect(url_for('pate.defrost', week=ws))
        result = 'fail' if fails else 'pass'
        conn.execute('''UPDATE pate_defrosts SET
            used_on=?, used_time=?, centre_temp=?, outer_temp=?, no_frozen_centre=?,
            covered=?, within_use_by=?, check_result=?, check_action=?, checked_by=?,
            check_entered_at=? WHERE id=?''',
            (v['used_on'], v['used_time'], v['centre_temp'], v['outer_temp'],
             v['no_frozen_centre'], v['covered'], v['within_use_by'], result,
             v['check_action'], v['checked_by'], _now_stamp(), did))
        store_name = _store_name(conn, rec['store_id'])
    if result == 'fail':
        _notify(f'⚠️ Pâté FAILED before-use check — {rec["batch_id"]} ({store_name})',
                [f'Batch: {rec["batch_id"]}  ·  Fridge: {rec["fridge_id"] or "-"}',
                 f'Centre {v["centre_temp"]:g}°C · Outer {v["outer_temp"]:g}°C · '
                 f'Fridge {_fmt_t(rec["fridge_temp"])}°C',
                 'Failed: ' + '; '.join(fails),
                 f'Action: {v["check_action"]}'],
                link_path='/pate/defrost', actor=v['checked_by'])
        flash(f'Batch {rec["batch_id"]} FAILED — do not use. Manager notified.', 'danger')
    else:
        flash(f'Batch {rec["batch_id"]} passed — OK to use.', 'success')
    return redirect(url_for('pate.defrost', week=ws, saved=1))


@pate_bp.route('/defrost/<int:did>/eod', methods=['POST'])
@_login_required
def defrost_eod(did):
    with _get_db() as conn:
        rec = _own_defrost(conn, did)
        if not rec:
            return redirect(url_for('pate.defrost'))
        ws = _week_start(rec['moved_on']).isoformat()
        action = _s('eod_action')
        balance = _i('eod_balance')
        by = _s('eod_by')
        if action not in EOD_ACTIONS or balance is None or not by:
            flash('Enter tubs remaining, the action and staff initials.', 'danger')
            return redirect(url_for('pate.defrost', week=ws))
        if action == 'keep' and rec['check_result'] == 'fail':
            flash('A batch that failed its check cannot be kept for use — discard it '
                  'or record an incident.', 'danger')
            return redirect(url_for('pate.defrost', week=ws))
        conn.execute('''UPDATE pate_defrosts SET eod_on=?, eod_balance=?, eod_action=?,
            eod_note=?, eod_by=?, eod_entered_at=? WHERE id=?''',
            (_s('eod_on', perth_today().isoformat()), balance, action, _s('eod_note'), by,
             _now_stamp(), did))
    flash(f'End of day recorded for {rec["batch_id"]}: {EOD_ACTIONS[action]}.', 'success')
    return redirect(url_for('pate.defrost', week=ws, saved=1))


@pate_bp.route('/defrost/<int:did>/edit', methods=['POST'])
@_admin_required
def defrost_edit(did):
    with _get_db() as conn:
        rec = _own_defrost(conn, did)
        if not rec:
            return redirect(url_for('pate.defrost'))
        v = _stage1_form()
        if not v['batch_id']:
            return redirect(url_for('pate.defrost', week=_week_start(rec['moved_on']).isoformat()))
        merged = {**rec, **v,
                  'centre_temp': _f('centre_temp'), 'outer_temp': _f('outer_temp'),
                  'used_on': _s('used_on'), 'used_time': _s('used_time'),
                  'no_frozen_centre': _cb('no_frozen_centre'), 'covered': _cb('covered'),
                  'within_use_by': _cb('within_use_by'),
                  'check_action': _s('check_action'), 'checked_by': _s('checked_by')}
        checked = merged['centre_temp'] is not None or merged['outer_temp'] is not None
        result = ('fail' if defrost_failures(merged) else 'pass') if checked else ''
        conn.execute('''UPDATE pate_defrosts SET
            batch_id=?, fridge_id=?, moved_on=?, moved_time=?, quantity=?, freezer_temp=?,
            fridge_temp=?, use_by_date=?, moved_by=?, used_on=?, used_time=?, centre_temp=?,
            outer_temp=?, no_frozen_centre=?, covered=?, within_use_by=?, check_result=?,
            check_action=?, checked_by=? WHERE id=?''',
            (merged['batch_id'], merged['fridge_id'], merged['moved_on'], merged['moved_time'],
             merged['quantity'], merged['freezer_temp'], merged['fridge_temp'],
             merged['use_by_date'], merged['moved_by'], merged['used_on'], merged['used_time'],
             merged['centre_temp'], merged['outer_temp'], merged['no_frozen_centre'],
             merged['covered'], merged['within_use_by'], result, merged['check_action'],
             merged['checked_by'], did))
    flash('Defrosting row updated.', 'success')
    return redirect(url_for('pate.defrost', week=_week_start(merged['moved_on']).isoformat()))


@pate_bp.route('/defrost/<int:did>/delete', methods=['POST'])
@_admin_required
def defrost_delete(did):
    guard, gp = store_guard_clause()
    with _get_db() as conn:
        rec = _own_defrost(conn, did)
        conn.execute(f'DELETE FROM pate_defrosts WHERE id=? AND {guard}', [did] + gp)
    ws = _week_start(rec['moved_on'] if rec else None).isoformat()
    return redirect(url_for('pate.defrost', week=ws))


# ── Weekly verification ──────────────────────────────────────────────────────

@pate_bp.route('/verify', methods=['POST'])
@_admin_required
def verify():
    form = _s('form')
    ws = _week_start(_s('week_start'))
    target = 'pate.defrost' if form == 'defrost' else 'pate.receiving'
    manager = _s('manager')
    if form not in ('receiving', 'defrost') or not manager:
        flash('Enter the manager name to verify the week.', 'danger')
        return redirect(url_for(target, week=ws.isoformat()))
    with _get_db() as conn:
        conn.execute('''INSERT INTO pate_verifications
            (store_id, form, week_start, manager, verified_on, entered_at) VALUES (?,?,?,?,?,?)
            ON CONFLICT(store_id, form, week_start)
            DO UPDATE SET manager=excluded.manager, verified_on=excluded.verified_on,
                          entered_at=excluded.entered_at''',
            (current_store_id(), form, ws.isoformat(), manager,
             perth_today().isoformat(), _now_stamp()))
    flash('Week verified.', 'success')
    return redirect(url_for(target, week=ws.isoformat()))


@pate_bp.route('/verify/clear', methods=['POST'])
@_admin_required
def verify_clear():
    form = _s('form')
    ws = _week_start(_s('week_start'))
    with _get_db() as conn:
        conn.execute('DELETE FROM pate_verifications WHERE store_id=? AND form=? AND week_start=?',
                     (current_store_id(), form, ws.isoformat()))
    target = 'pate.defrost' if form == 'defrost' else 'pate.receiving'
    return redirect(url_for(target, week=ws.isoformat()))


# ── PDF (laid out like the paper forms) ──────────────────────────────────────

def _d(iso):
    try:
        return datetime.strptime(iso, '%Y-%m-%d').strftime('%d/%m')
    except Exception:
        return iso or ''


def _dmy(iso):
    try:
        return datetime.strptime(iso, '%Y-%m-%d').strftime('%d/%m/%Y')
    except Exception:
        return iso or ''


def _pdf(title, header_bits, instructions, headers, widths, body_rows, notes,
         verification, fname, bad_cells=()):
    from io import BytesIO
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    base = getSampleStyleSheet()
    serif = 'Times-Roman'
    brand = ParagraphStyle('brand', parent=base['Normal'], fontName='Times-Italic',
                           fontSize=14, leading=17)
    ttl = ParagraphStyle('ttl', parent=base['Normal'], fontName=serif, fontSize=13, leading=16)
    txt = ParagraphStyle('txt', parent=base['Normal'], fontName=serif, fontSize=10.5, leading=13)
    note = ParagraphStyle('note', parent=base['Normal'], fontName=serif, fontSize=9.5,
                          leading=12, spaceAfter=4)
    th = ParagraphStyle('th', parent=base['Normal'], fontName='Times-Bold', fontSize=8,
                        leading=9.5)
    td = ParagraphStyle('td', parent=base['Normal'], fontName=serif, fontSize=8, leading=9.5)

    story = [Paragraph('MCQ Café', brand), Paragraph(escape(title), ttl), Spacer(1, 3 * mm),
             Paragraph(header_bits, txt), Paragraph(instructions, txt), Spacer(1, 2.5 * mm)]

    data = [[Paragraph(h, th) for h in headers]]
    for row in body_rows:
        data.append([Paragraph(c, td) for c in row])
    min_rows = 6
    while len(data) < min_rows + 1:
        data.append([''] * len(headers))
    usable = landscape(A4)[0] - 24 * mm
    tbl = Table(data, colWidths=[usable * w for w in widths], repeatRows=1,
                rowHeights=[None] + [11 * mm] * (len(data) - 1))
    style = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#EEF1F4')),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#B8BEC6')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 3), ('RIGHTPADDING', (0, 0), (-1, -1), 3),
        ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
    ]
    for (r, c) in bad_cells:
        style.append(('BACKGROUND', (c, r + 1), (c, r + 1), colors.HexColor('#FDE2E2')))
    tbl.setStyle(TableStyle(style))
    story += [tbl, Spacer(1, 5 * mm)]
    for head, body in notes:
        story.append(Paragraph(f'<b>{escape(head)}:</b> {escape(body)}', note))
    if verification:
        ver = (f'<b>Verification:</b> Manager: <u>&nbsp;{escape(verification["manager"])}&nbsp;</u>'
               f'&nbsp;&nbsp;&nbsp;Date: <u>&nbsp;{_dmy(verification["verified_on"])}&nbsp;</u>')
    else:
        ver = ('<b>Verification:</b> Manager: ____________________&nbsp;&nbsp;&nbsp;'
               'Date: ____________')
    story.append(Paragraph(ver + '&nbsp;&nbsp;&nbsp; Record checks at the time of the check. '
                           'Do not backfill. Keep records for at least 3 months.', note))

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm, title=title)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, mimetype='application/pdf', as_attachment=True, download_name=fname)


@pate_bp.route('/receiving/pdf')
@_login_required
def receiving_pdf():
    from html import escape
    sid = current_store_id()
    ws = _week_start(request.args.get('week'))
    with _get_db() as conn:
        rows = _receipts_for_week(conn, sid, ws)
        store_name = _store_name(conn, sid)
        ver = _verification(conn, sid, 'receiving', ws)
    body, bad = [], []
    for i, r in enumerate(rows):
        pkg_ok = all(r[k] for k, _ in PKG_CHECKS)
        pkg = 'All OK' if pkg_ok else 'Missing: ' + ', '.join(
            lbl for k, lbl in PKG_CHECKS if not r[k])
        cond = r['condition'].title()
        if r['condition'] == 'frozen':
            cond += ' — solid' if r['frozen_solid'] else ' — NOT solid'
        temp = _fmt_t(r['temp_c'])
        if r['temp_method'] == 'between':
            temp += ' (between packs)'
        body.append([
            f'Pâté<br/>Batch: {escape(r["batch_id"])}',
            escape(f'{r["sending_store"]} → {store_name}' if r['sending_store'] else ''),
            escape(f'{r["quantity"]} tubs' if r['quantity'] is not None else ''),
            f'{_d(r["received_on"])}<br/>{escape(r["received_time"])}',
            escape(cond),
            escape(temp),
            escape(pkg) + (f'<br/>Use-by {_d(r["use_by_date"])}' if r['use_by_date'] else ''),
            escape(DECISIONS.get(r['decision'], r['decision'])),
            escape(r['action'] or ''),
            escape(r['receiver'] or ''),
        ])
        if r['failures']:
            if r['condition'] == 'chilled' and r['temp_c'] is not None and r['temp_c'] > CHILLED_MAX:
                bad.append((i, 5))
            if r['condition'] == 'frozen' and not r['frozen_solid']:
                bad.append((i, 4))
            if not pkg_ok:
                bad.append((i, 6))
        if r['decision'] != 'accept':
            bad.append((i, 7))
    we = ws + timedelta(days=6)
    header = (f'Receiving store: <u>&nbsp;{escape(store_name)}&nbsp;</u>&nbsp;&nbsp;&nbsp;&nbsp;'
              f'Week from: <u>&nbsp;{_dmy(ws.isoformat())}&nbsp;</u>&nbsp; to: '
              f'<u>&nbsp;{_dmy(we.isoformat())}&nbsp;</u>')
    instr = ('Instructions: Use one row per batch received from another store or production '
             'kitchen. Check before accepting. Enter actual measurements and decisions.')
    return _pdf('Pâté Receiving Record', header, instr,
                ['Food / batch ID', 'Sending store / kitchen', 'Quantity received',
                 'Received date / time', 'Condition frozen / chilled', 'Pâté temp on receipt °C',
                 'Packaging / label check', 'Accept / reject / hold', 'Action / comments',
                 'Receiver initials'],
                (0.09, 0.13, 0.07, 0.08, 0.09, 0.10, 0.15, 0.08, 0.14, 0.07),
                body, RECEIVING_NOTES, ver,
                f'MCQ_Pate_Receiving_{store_name.replace(" ", "_")}_{ws.isoformat()}.pdf', bad)


@pate_bp.route('/defrost/pdf')
@_login_required
def defrost_pdf():
    from html import escape
    sid = current_store_id()
    ws = _week_start(request.args.get('week'))
    with _get_db() as conn:
        rows = _defrosts_for_week(conn, sid, ws)
        store_name = _store_name(conn, sid)
        ver = _verification(conn, sid, 'defrost', ws)
    body, bad = [], []
    for i, r in enumerate(rows):
        if r['check_result']:
            res = 'Pass' if r['check_result'] == 'pass' else 'FAIL'
            if r['check_action']:
                res += f' — {r["check_action"]}'
        else:
            res = 'Not checked yet'
        before = ''
        if r['highest'] is not None:
            before = (f'{r["highest"]:g} (centre {_fmt_t(r["centre_temp"])} / '
                      f'outer {_fmt_t(r["outer_temp"])})')
        eod = ''
        if r['eod_action']:
            eod = (f'{r["eod_balance"]} tubs<br/>{escape(EOD_ACTIONS.get(r["eod_action"], ""))}'
                   + (f'<br/>{escape(r["eod_note"])}' if r['eod_note'] else ''))
        initials = ' / '.join(x for x in (r['moved_by'], r['checked_by'], r['eod_by']) if x)
        body.append([
            f'Pâté<br/>Batch: {escape(r["batch_id"])}'
            + (f'<br/>Fridge {escape(r["fridge_id"])}' if r['fridge_id'] else ''),
            f'{_d(r["moved_on"])}<br/>{escape(r["moved_time"])}',
            escape(f'{r["quantity"]} tubs' if r['quantity'] is not None else ''),
            escape(_fmt_t(r['freezer_temp'])),
            escape(_fmt_t(r['fridge_temp'])),
            (f'{_d(r["used_on"])}<br/>{escape(r["used_time"])}' if r['used_on'] else ''),
            escape(before),
            escape(res),
            eod,
            escape(initials),
        ])
        if r['fridge_bad']:
            bad.append((i, 4))
        if r['highest'] is not None and r['highest'] > CHILLED_MAX:
            bad.append((i, 6))
        if r['check_result'] == 'fail':
            bad.append((i, 7))
    we = ws + timedelta(days=6)
    fridges = sorted({r['fridge_id'] for r in rows if r['fridge_id']})
    header = (f'Store: <u>&nbsp;{escape(store_name)}&nbsp;</u>&nbsp;&nbsp;&nbsp;&nbsp;'
              f'Week from: <u>&nbsp;{_dmy(ws.isoformat())}&nbsp;</u>&nbsp; to: '
              f'<u>&nbsp;{_dmy(we.isoformat())}&nbsp;</u>&nbsp;&nbsp;&nbsp;&nbsp;'
              f'Fridge ID: <u>&nbsp;{escape(", ".join(fridges)) or "&nbsp;" * 12}&nbsp;</u>')
    instr = ('<b>Instructions:</b> Use one row per batch. Record details when transferring from '
             'freezer to fridge and when checking before use.')
    return _pdf('Pâté Defrosting Record', header, instr,
                ['Food / batch ID', 'Date / time moved to fridge', 'Quantity to defrost',
                 'Freezer temp °C', 'Fridge temp °C', 'Date / time first used',
                 'Pâté temp before use °C', 'Check result', 'End of day balance / action',
                 'Staff initials'],
                (0.10, 0.10, 0.07, 0.07, 0.07, 0.09, 0.13, 0.13, 0.14, 0.10),
                body, DEFROST_NOTES, ver,
                f'MCQ_Pate_Defrost_{store_name.replace(" ", "_")}_{ws.isoformat()}.pdf', bad)
