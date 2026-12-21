"""One-time branch data importer.

Loads the Subiaco setup workbook into store_id=3 without touching Mirrabooka.
The importer is idempotent through an audit_log marker so app restarts do not
overwrite later admin edits made in the web UI.
"""
from __future__ import annotations

import os
import re
import sqlite3
from typing import Any

from openpyxl import load_workbook

from packaging_routes import JACCUS_PRICE_DATA, SUBIACO_PACKAGING_DELIVERY_DAYS


SUBIACO_STORE_ID = 3
MARKER = 'subiaco_branch_seed_v1'
PRICE_MARKER = 'subiaco_packaging_prices_from_pdf_v1'
CONTACT_FIX_MARKER = 'subiaco_contact_fix_v1'

# ── Morley (store_id=2) Cashier checklist ─────────────────────────────────────
# Morley has no branch workbook; its Cashier (take_order) Opening + Closing
# tasks are hardcoded from the store's handwritten operations notes. Seeded once
# (guarded by an audit_log marker) so later admin edits in the web UI survive
# restarts. Bump the marker version if these lists change and must re-seed.
MORLEY_STORE_ID = 2
MORLEY_CHECKLIST_MARKER = 'morley_cashier_checklist_v1'

MORLEY_CASHIER_OPENING = [
    'Enter door code (3 or 4); log in to POS as Cashier; turn on the coffee machine & hot-water machine',
    'Uniform check; wear gloves when handling/filling food',
    'Set up the Noodle bar — fill items from the freezer & fridge (odourless items & small trays first, then medium, then mixed sizes)',
    'Peel & prep vegetables for all trays',
    'Organise the pastry display & set out latte/name labels; if an item is out of stock, buy it, scan the barcode & photograph the receipt',
    'Make tropical fruit juice (apple + orange, orange peeled) — 1 jug weekdays / 2 jugs weekend; if it runs out early, make to order',
    'Prepare fruit & peel pomelo for the afternoon service',
    'Make sugarcane juice — 1 jug (bring sugarcane from storage each morning); if it runs out early, make to order',
    'Make milk coffee (750 ml black coffee + 1 can condensed milk, then 650 ml fresh milk) — 4–5 jugs weekdays / 6–7 jugs weekend',
    'Prepare 2 jugs of black coffee for iced-black-coffee orders',
    'Brew hot tea (¼ cup steeped tea leaves into the thermos, topped with hot water) ready to serve',
    'Arrange the customer order line-up; counter clean & ready for service',
]

MORLEY_CASHIER_CLOSING = [
    'Take orders, serve customers & resolve service issues during the shift (review menu & promos: banh mi + coffee $10, big meal combo $17)',
    'Collect & clear the fried-food counter; turn off one machine',
    'Clean & turn off all machines — outdoor coffee machine, juicer, tea urn, sugarcane machine, and all juice/coffee/cane jugs',
    'Clean the juice-counter trays & wrap food',
    'Clean the noodle counter & cooking area — wrap all trays; sort meat/fish cake/cheese → freezer, vegetables → cold fridge',
    'Close the curtains & clean/tidy the surrounding area',
    'Dining area, fried-food counter & cashier — sweep & put chairs up; refill spoons, chopsticks, straws & paper if low; wipe the front of the fried-food counter & cashier',
    'Refill drinking water in the fridge in front of the counter',
    'Check coffee is ready for tomorrow (2 shifts / 2 black coffee)',
    'Refill cup lids & cups',
    'Check stock — if low, buy at the supermarket (scan the barcode) or record it for the restaurant',
    'Turn off & check all equipment — gas, cabinets/shelves & machines',
    'Take photos & send the closing report to the restaurant + cf group: dining area, coffee counter, outdoor drinks fridge, fried food, banh mi, both kitchen sides, bins',
]

# ── Noodle Bar checklist (Morley + Subiaco) ──────────────────────────────────
# From the Noodle Bar staff timetable: everything before 3 PM is the Opening
# section, the 3:00 PM onward stock/pack-down routine is the Closing section.
NOODLE_BAR_MARKER = 'noodle_bar_checklist_v1'
NOODLE_BAR_STORE_IDS = (MORLEY_STORE_ID, SUBIACO_STORE_ID)

NOODLE_BAR_OPENING = [
    '10:00 AM — Arrive on time',
    '10:00 AM — Check & clean the display / topping fridge area if needed',
    '10:05 AM — Check all toppings and sauces',
    '10:05 AM — Inform the kitchen if anything needs to be prepared or refilled',
    '10:10 AM — Dry the bowls and make sure they are ready for service',
    '10:30 AM–2:00 PM — Serve customers & refill toppings when needed',
    '10:30 AM–2:00 PM — Clean tables & chairs; clear used bowls, plates and cutlery',
    '2:30–3:00 PM — Break time',
]

NOODLE_BAR_CLOSING = [
    '3:00–4:00 PM — Check stock levels',
    '3:00–4:00 PM — Fill in the stock/prep list for items running low that need preparing for tomorrow',
    '3:00–4:00 PM — Prepare stock for the required items',
    '3:00–4:00 PM — Refill noodles',
    '4:00–4:15 PM — Put toppings away properly',
    '4:00–4:15 PM — Clean the topping fridge / display area thoroughly',
]

# Subiaco's Jaccus packaging contact (from branch.xlsx). A historic global
# UPDATE in init_packaging clobbered this with Mirrabooka's "Khoi: 0449819235"
# on every startup; _fix_subiaco_contact restores it once.
SUBIACO_PACKAGING_CONTACT = 'Kenny Ho — 0406552462 — mcqsubiaco@mcqinternational.com'
MIRRABOOKA_PACKAGING_CONTACT = 'Khoi: 0449819235'

DAYS = {
    'mon': 'mon', 'monday': 'mon',
    'tue': 'tue', 'tues': 'tue', 'tuesday': 'tue',
    'wed': 'wed', 'wednesday': 'wed',
    'thu': 'thu', 'thur': 'thu', 'thurs': 'thu', 'thursday': 'thu',
    'fri': 'fri', 'friday': 'fri',
    'sat': 'sat', 'saturday': 'sat',
    'sun': 'sun', 'sunday': 'sun',
}

VALID_CHECKLISTS = {'take_order', 'banh_mi', 'chef', 'grill_beef', 'serve_order', 'noodle_bar',
                    'cashier_drink', 'kitchenhand_chef'}
VALID_TEMP_TYPES = {'banh_mi', 'chef', 'pastry'}
VALID_KINDS = {'cold', 'room', 'hot', 'freezer'}

PREP_STATION_COLORS = {
    'banh mi station': '#FF9800',
    'pho / kitchen station': '#F44336',
    'drink station': '#00BCD4',
    'chef / general prep': '#4CAF50',
}


def _s(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value)).strip()
    return str(value).strip()


def _phone(value: Any) -> str:
    text = _s(value)
    if not text:
        return ''
    if re.fullmatch(r'\d+', text) and len(text) == 9 and text.startswith('4'):
        return '0' + text
    return text


def _num(value: Any, default: float = 0.0) -> float:
    if value is None or value == '':
        return default
    if isinstance(value, (int, float)):
        return float(value)
    m = re.search(r'-?\d+(?:\.\d+)?', str(value))
    return float(m.group(0)) if m else default


def _qty(value: Any) -> int:
    try:
        return max(0, int(round(_num(value, 0))))
    except Exception:
        return 0


def _bool(value: Any) -> int:
    return 1 if _s(value).lower() in {'yes', 'y', 'true', '1', 'on'} else 0


def _kind(value: Any, default: str = 'cold') -> str:
    k = _s(value).lower()
    return k if k in VALID_KINDS else default


def _days(value: Any) -> str:
    raw = _s(value).lower()
    if not raw:
        return ''
    out: list[str] = []
    for part in re.split(r'[,/; ]+', raw):
        d = DAYS.get(part.strip().lower())
        if d and d not in out:
            out.append(d)
    return ','.join(out)


def _rows(ws, header_label: str) -> list[list[Any]]:
    start = None
    for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
        if _s(row[0]).lower() == header_label.lower():
            start = idx + 1
            break
    if start is None:
        return []
    data = []
    for row in ws.iter_rows(min_row=start, values_only=True):
        vals = list(row)
        if not any(_s(v) for v in vals):
            continue
        data.append(vals)
    return data


def _prep_station_id(conn: sqlite3.Connection, station_name: str) -> int:
    name = station_name.strip()
    row = conn.execute(
        'SELECT id FROM prep_stations WHERE lower(name_en)=lower(?) AND active=1',
        (name,)).fetchone()
    if row:
        return row['id']
    next_order = conn.execute(
        'SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM prep_stations'
    ).fetchone()['n']
    color = PREP_STATION_COLORS.get(name.lower(), '#607D8B')
    cur = conn.execute('''INSERT INTO prep_stations
        (name_en, name_vi, color, sort_order, active)
        VALUES (?, '', ?, ?, 1)''', (name, color, next_order))
    return cur.lastrowid


def _seed_store(conn: sqlite3.Connection) -> None:
    # Passwords are only set when the store has none yet. This runs on EVERY app
    # restart, so unconditionally writing them (as before) reset the Subiaco
    # password back to the default every time — silently breaking login for a
    # team that had changed it in Manage Stores. Same clobber-on-startup class of
    # bug as _fix_subiaco_contact below. Identity fields (name/address/phone/
    # active) still sync; the secrets are preserved once set.
    conn.execute('''UPDATE stores
        SET name=?, address=?, phone=?, active=1,
            user_password=CASE WHEN COALESCE(user_password,'')='' THEN ? ELSE user_password END,
            admin_password=CASE WHEN COALESCE(admin_password,'')='' THEN ? ELSE admin_password END,
            kitchen_password=CASE WHEN COALESCE(kitchen_password,'')='' THEN ? ELSE kitchen_password END
        WHERE id=?''',
        ('Subiaco',
         '4A Seddon St, Subiaco WA 6008',
         '0406552462',
         '8888', '8888', 'banhmivietnam',
         SUBIACO_STORE_ID))


def _seed_staff(conn: sqlite3.Connection, wb) -> None:
    for row in _rows(wb['2. Staff Members'], 'Full name'):
        name = _s(row[0])
        if not name:
            continue
        conn.execute('''INSERT INTO staff_members
            (name, role, phone, email, emergency_contact, active, store_id)
            VALUES (?,?,?,?,?,1,?)
            ON CONFLICT(name, store_id) DO UPDATE SET
                role=excluded.role,
                phone=excluded.phone,
                email=excluded.email,
                emergency_contact=excluded.emergency_contact,
                active=1''',
            (name, _s(row[1]), _phone(row[2]), _s(row[3]).strip(),
             _phone(row[4]) if len(row) > 4 else '', SUBIACO_STORE_ID))


def _seed_checklists(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM checklist_task_templates WHERE store_id=?', (SUBIACO_STORE_ID,))
    order: dict[tuple[str, str], int] = {}
    for row in _rows(wb['4. Daily Checklists'], 'Station (chk_type)'):
        chk_type, section, task = _s(row[0]), _s(row[1]).lower(), _s(row[2])
        if chk_type not in VALID_CHECKLISTS or section not in {'opening', 'closing'} or not task:
            continue
        key = (chk_type, section)
        idx = order.get(key, 0)
        conn.execute('''INSERT INTO checklist_task_templates
            (chk_type, section, task_order, task_name, store_id)
            VALUES (?,?,?,?,?)''', (chk_type, section, idx, task, SUBIACO_STORE_ID))
        order[key] = idx + 1


def _seed_temperatures(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM temp_food_templates WHERE store_id=?', (SUBIACO_STORE_ID,))
    order: dict[str, int] = {}
    for row in _rows(wb['5. Food Temperature Items'], 'Record (banh_mi/chef/pastry)'):
        temp_type, food = _s(row[0]), _s(row[1])
        if temp_type not in VALID_TEMP_TYPES or not food:
            continue
        idx = order.get(temp_type, 0)
        conn.execute('''INSERT INTO temp_food_templates
            (temp_type, food_order, food_name, food_kind, store_id)
            VALUES (?,?,?,?,?)''',
            (temp_type, idx, food, _kind(row[2] if len(row) > 2 else None), SUBIACO_STORE_ID))
        order[temp_type] = idx + 1


def _seed_equipment(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM equipment_temp_readings WHERE store_id=?', (SUBIACO_STORE_ID,))
    conn.execute('DELETE FROM equipment_units WHERE store_id=?', (SUBIACO_STORE_ID,))
    for idx, row in enumerate(_rows(wb['6. Equipment (Fridges)'], 'Equipment name')):
        name = _s(row[0])
        if not name:
            continue
        conn.execute('''INSERT INTO equipment_units
            (name, kind, sort_order, active, store_id)
            VALUES (?,?,?,1,?)''',
            (name, _kind(row[1] if len(row) > 1 else None), idx, SUBIACO_STORE_ID))


def _seed_prep(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM prep_task_templates WHERE store_id=?', (SUBIACO_STORE_ID,))
    orders: dict[int, int] = {}
    for row in _rows(wb['7. Prep Timetable'], 'Station'):
        station, task = _s(row[0]), _s(row[1])
        if not station or not task:
            continue
        station_id = _prep_station_id(conn, station)
        idx = orders.get(station_id, 0)
        conn.execute('''INSERT INTO prep_task_templates
            (task_name_en, task_name_vi, station_id, default_time, active_days,
             default_assignee, is_supplier, supplier_name, sort_order, active, store_id)
            VALUES (?, '', ?, ?, ?, '', 0, '', ?, 1, ?)''',
            (task, station_id, _s(row[3]) if len(row) > 3 else '',
             _days(row[2] if len(row) > 2 else None), idx, SUBIACO_STORE_ID))
        orders[station_id] = idx + 1


def _seed_packaging(conn: sqlite3.Connection, wb) -> None:
    old_suppliers = [r['id'] for r in conn.execute(
        'SELECT id FROM packaging_suppliers WHERE store_id=?', (SUBIACO_STORE_ID,)).fetchall()]
    for sid in old_suppliers:
        conn.execute('DELETE FROM packaging_items WHERE supplier_id=?', (sid,))
    conn.execute('DELETE FROM packaging_suppliers WHERE store_id=?', (SUBIACO_STORE_ID,))

    fields = {_s(r[0]).lower(): _s(r[1]) for r in _rows(wb['8. Packaging Supplier'], 'Field') if _s(r[0])}
    cur = conn.execute('''INSERT INTO packaging_suppliers
        (name, email, phone, cc_emails, delivery_days, cafe_name, cafe_address,
         cafe_contacts, notes, active, sort_order, store_id)
        VALUES (?,?,?,?,?,?,?,?,'',1,0,?)''',
        (fields.get('supplier name', 'Jaccus Trading'),
         fields.get('order email', ''),
         fields.get('phone', ''),
         fields.get('cc email', ''),
         SUBIACO_PACKAGING_DELIVERY_DAYS,
         'Saigon Alley by MCQ Street Food — SUBIACO',
         fields.get('deliver-to address', '4A Seddon St, Subiaco WA 6008'),
         SUBIACO_PACKAGING_CONTACT,
         SUBIACO_STORE_ID))
    supplier_id = cur.lastrowid
    for idx, row in enumerate(_rows(wb['9. Packaging Items'], 'Product code')):
        code, en, vi = _s(row[0]), _s(row[1]), _s(row[2])
        if not (code or en):
            continue
        unit = _s(row[3] if len(row) > 3 else '') or 'carton'
        qty_val = row[4] if len(row) > 4 else None
        if isinstance(row[3] if len(row) > 3 else None, (int, float)) and not qty_val:
            qty_val, unit = row[3], 'carton'
        unit_measure, unit_price = JACCUS_PRICE_DATA.get(code, ('', 0))
        conn.execute('''INSERT INTO packaging_items
            (supplier_id, product_code, name_en, name_vi, unit, unit_measure,
             unit_price, default_qty, sort_order, active)
            VALUES (?,?,?,?,?,?,?,?,?,1)''',
            (supplier_id, code, en, vi, unit, unit_measure, unit_price, _qty(qty_val), idx))


def _sync_packaging_prices(conn: sqlite3.Connection) -> None:
    """Apply the PDF price list to Subiaco's existing Jaccus catalogue once."""
    exists = conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1', (PRICE_MARKER,)).fetchone()
    if exists:
        return
    updated = 0
    for product_code, (unit_measure, unit_price) in JACCUS_PRICE_DATA.items():
        cur = conn.execute('''UPDATE packaging_items
            SET unit_measure=?, unit_price=?
            WHERE product_code=? AND active=1 AND supplier_id IN (
                SELECT id FROM packaging_suppliers
                WHERE store_id=? AND lower(name)=lower('Jaccus Trading') AND active=1
            )''', (unit_measure, unit_price, product_code, SUBIACO_STORE_ID))
        updated += cur.rowcount or 0
    conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
        VALUES (?, 'migration', 'system', ?)''',
        (PRICE_MARKER, f'Applied Jaccus PDF price list to {updated} Subiaco packaging item(s).'))


def _fix_subiaco_contact(conn: sqlite3.Connection) -> None:
    """Restore Subiaco's Jaccus packaging contact once.

    Earlier builds clobbered every branch's contact with Mirrabooka's on each
    startup. Now that init_packaging only touches store_id=1, repair the live
    Subiaco row — but only if it is still blank or holds the clobbered Mirrabooka
    value, so genuine admin edits are never overwritten. Guarded by an audit
    marker so it runs at most once.
    """
    if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1', (CONTACT_FIX_MARKER,)).fetchone():
        return
    cur = conn.execute('''UPDATE packaging_suppliers
        SET cafe_contacts=?
        WHERE store_id=? AND lower(name)=lower('Jaccus Trading') AND active=1
          AND (COALESCE(cafe_contacts,'')='' OR cafe_contacts=?)''',
        (SUBIACO_PACKAGING_CONTACT, SUBIACO_STORE_ID, MIRRABOOKA_PACKAGING_CONTACT))
    conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
        VALUES (?, 'migration', 'system', ?)''',
        (CONTACT_FIX_MARKER, f'Restored Subiaco Jaccus contact on {cur.rowcount or 0} row(s).'))


def _fix_subiaco_delivery_days(conn: sqlite3.Connection) -> None:
    """Subiaco packaging orders must default to Tue/Thu supplier delivery."""
    conn.execute('''UPDATE packaging_suppliers
        SET delivery_days=?
        WHERE store_id=? AND active=1''',
        (SUBIACO_PACKAGING_DELIVERY_DAYS, SUBIACO_STORE_ID))


def _seed_pastry(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM pastry_items WHERE store_id=?', (SUBIACO_STORE_ID,))
    conn.execute('DELETE FROM pastry_suppliers WHERE store_id=?', (SUBIACO_STORE_ID,))
    suppliers: dict[str, int] = {}

    def supplier_id(name: str) -> int | None:
        name = name.strip()
        if not name:
            return None
        key = name.lower()
        if key in suppliers:
            return suppliers[key]
        cur = conn.execute('''INSERT INTO pastry_suppliers (name, phone, active, store_id)
            VALUES (?, '', 1, ?)''', (name, SUBIACO_STORE_ID))
        suppliers[key] = cur.lastrowid
        return cur.lastrowid

    for idx, row in enumerate(_rows(wb['10. Pastry Items'], 'Name (EN)')):
        name_en, name_vi, sup = _s(row[0]), _s(row[1]), _s(row[2])
        if not name_en:
            continue
        conn.execute('''INSERT INTO pastry_items
            (name_en, name_vi, supplier_id, selling_price, cost_price, delivery_days,
             returnable, on_order_only, active, sort_order, store_id)
            VALUES (?,?,?,?,?,?,?,?,1,?,?)''',
            (name_en, name_vi, supplier_id(sup), _num(row[3] if len(row) > 3 else None),
             _num(row[4] if len(row) > 4 else None), _days(row[5] if len(row) > 5 else None),
             _bool(row[6] if len(row) > 6 else None), _bool(row[7] if len(row) > 7 else None),
             idx, SUBIACO_STORE_ID))


def _seed_structure(conn: sqlite3.Connection, wb) -> None:
    conn.execute('DELETE FROM structure_members WHERE store_id=?', (SUBIACO_STORE_ID,))
    conn.execute('DELETE FROM structure_departments WHERE store_id=?', (SUBIACO_STORE_ID,))
    conn.execute('DELETE FROM structure_meta WHERE store_id=?', (SUBIACO_STORE_ID,))
    conn.execute('''INSERT INTO structure_meta(key, value, store_id) VALUES
        ('manager_name', 'Kenny', ?),
        ('manager_title', 'MANAGER', ?),
        ('live_updated_by', 'subiaco-seed', ?),
        ('live_updated_at', datetime('now','localtime'), ?)''',
        (SUBIACO_STORE_ID, SUBIACO_STORE_ID, SUBIACO_STORE_ID, SUBIACO_STORE_ID))

    colors = ['#2F83C2', '#CF850D', '#D75435', '#1AA17E', '#96394E', '#704C31']
    departments: dict[str, int] = {}
    for row in _rows(wb['3. Staff Structure'], 'Department'):
        dept, person, level = _s(row[0]).upper(), _s(row[1]), _s(row[2]).upper()
        if not dept or dept in {'MANAGER', 'SUPERVISOR'}:
            continue
        if dept not in departments:
            cur = conn.execute('''INSERT INTO structure_departments
                (name, color, lead_name, lead_badge, sort_order, active, store_id)
                VALUES (?,?,?,?,?,1,?)''',
                (dept, colors[len(departments) % len(colors)], person,
                 level or 'LEAD', len(departments), SUBIACO_STORE_ID))
            departments[dept] = cur.lastrowid
        elif person:
            dept_id = departments[dept]
            sort_order = conn.execute('''SELECT COALESCE(MAX(sort_order), -1) + 1 AS n
                FROM structure_members WHERE department_id=?''', (dept_id,)).fetchone()['n']
            conn.execute('''INSERT INTO structure_members
                (department_id, level_label, staff_name, sort_order, active, store_id)
                VALUES (?,?,?,?,1,?)''',
                (dept_id, level, person, sort_order, SUBIACO_STORE_ID))


def _seed_email(conn: sqlite3.Connection) -> None:
    conn.execute('INSERT OR IGNORE INTO email_settings (store_id, from_name) VALUES (?, ?)',
                 (SUBIACO_STORE_ID, 'MCQ Subiaco Notification'))
    conn.execute('''UPDATE email_settings
        SET from_name=CASE WHEN COALESCE(from_name,'')='' THEN 'MCQ Subiaco Notification' ELSE from_name END
        WHERE store_id=?''', (SUBIACO_STORE_ID,))
    conn.execute('''INSERT INTO email_recipients
        (email, name, active, notify_checklist, notify_temperature, notify_violation,
         notify_issue, notify_prep, notify_training, notify_pastry, notify_jobs, store_id)
        VALUES ('mcqsubiaco@mcqinternational.com','Subiaco Manager',1,1,1,1,1,1,1,1,1,?)
        ON CONFLICT(email, store_id) DO UPDATE SET active=1, name=excluded.name''',
        (SUBIACO_STORE_ID,))


def _annotate_cert_notes(conn: sqlite3.Connection, wb) -> None:
    cert_names = [_s(r[0]) for r in _rows(wb['11. Food Safety Certs'], 'Staff name') if _s(r[0])]
    for name in cert_names:
        conn.execute('''UPDATE staff_members
            SET staff_notes=TRIM(COALESCE(staff_notes,'') || ' Food safety certificate listed in Subiaco workbook.')
            WHERE lower(name)=lower(?) AND store_id=? AND COALESCE(staff_notes,'') NOT LIKE '%Subiaco workbook%' ''',
            (name, SUBIACO_STORE_ID))


def seed_subiaco_branch(db_path: str, workbook_path: str | None = None) -> None:
    workbook_path = workbook_path or os.path.join(os.path.dirname(__file__), 'templates', 'branch.xlsx')
    if not os.path.exists(workbook_path):
        return
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        _seed_store(conn)
        exists = conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1', (MARKER,)).fetchone()
        if exists:
            _sync_packaging_prices(conn)
            _fix_subiaco_contact(conn)
            _fix_subiaco_delivery_days(conn)
            conn.commit()
            return
        wb = load_workbook(workbook_path, data_only=True)
        _seed_staff(conn, wb)
        _seed_checklists(conn, wb)
        _seed_temperatures(conn, wb)
        _seed_equipment(conn, wb)
        _seed_prep(conn, wb)
        _seed_packaging(conn, wb)
        _sync_packaging_prices(conn)
        _fix_subiaco_contact(conn)
        _fix_subiaco_delivery_days(conn)
        _seed_pastry(conn, wb)
        _seed_structure(conn, wb)
        _seed_email(conn)
        _annotate_cert_notes(conn, wb)
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MARKER, f'Seeded Subiaco branch data from {os.path.basename(workbook_path)}.'))
        conn.commit()
    finally:
        conn.close()


def seed_morley_branch(db_path: str) -> None:
    """Seed Morley's own Cashier (take_order) Opening + Closing checklist once.

    Morley (store_id=2) has no branch workbook, so the tasks are hardcoded above.
    Only store 2's take_order templates are touched — no passwords, no other data.
    Guarded by an audit_log marker so app restarts never overwrite later admin
    edits made through the web UI.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (MORLEY_CHECKLIST_MARKER,)).fetchone():
            return
        conn.execute('''DELETE FROM checklist_task_templates
            WHERE store_id=? AND chk_type=?''', (MORLEY_STORE_ID, 'take_order'))
        for section, tasks in (('opening', MORLEY_CASHIER_OPENING),
                               ('closing', MORLEY_CASHIER_CLOSING)):
            for idx, task in enumerate(tasks):
                conn.execute('''INSERT INTO checklist_task_templates
                    (chk_type, section, task_order, task_name, store_id)
                    VALUES ('take_order', ?, ?, ?, ?)''',
                    (section, idx, task, MORLEY_STORE_ID))
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MORLEY_CHECKLIST_MARKER,
             f'Seeded Morley Cashier checklist: {len(MORLEY_CASHIER_OPENING)} opening / '
             f'{len(MORLEY_CASHIER_CLOSING)} closing task(s).'))
        conn.commit()
    finally:
        conn.close()


def seed_noodle_bar_checklists(db_path: str) -> None:
    """Seed the Noodle Bar checklist templates for Morley + Subiaco once.

    Only the noodle_bar rows of stores 2 and 3 are touched. Guarded by an
    audit_log marker so restarts never overwrite later admin edits; bump the
    marker version if the lists change and must re-seed.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (NOODLE_BAR_MARKER,)).fetchone():
            return
        for store_id in NOODLE_BAR_STORE_IDS:
            conn.execute('''DELETE FROM checklist_task_templates
                WHERE store_id=? AND chk_type=?''', (store_id, 'noodle_bar'))
            for section, tasks in (('opening', NOODLE_BAR_OPENING),
                                   ('closing', NOODLE_BAR_CLOSING)):
                for idx, task in enumerate(tasks):
                    conn.execute('''INSERT INTO checklist_task_templates
                        (chk_type, section, task_order, task_name, store_id)
                        VALUES ('noodle_bar', ?, ?, ?, ?)''',
                        (section, idx, task, store_id))
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (NOODLE_BAR_MARKER,
             f'Seeded Noodle Bar checklist for stores {NOODLE_BAR_STORE_IDS}: '
             f'{len(NOODLE_BAR_OPENING)} opening / {len(NOODLE_BAR_CLOSING)} closing task(s).'))
        conn.commit()
    finally:
        conn.close()


# Subiaco runs combined stations: one Cashier - Drink checklist (take_order +
# serve_order) and one Kitchen Hand - Chef checklist (grill_beef + chef).
SUBIACO_MERGED_MARKER = 'subiaco_merged_checklists_v1'
SUBIACO_MERGED_SOURCES = {
    'cashier_drink':    ('take_order', 'serve_order'),
    'kitchenhand_chef': ('grill_beef', 'chef'),
}


# ── Morley food-temperature records ──────────────────────────────────────────
# Morley had no temp_food_templates rows, so its Food Temperature Records fell
# back to the built-in defaults. Copy Mirrabooka's live list so Morley owns an
# editable set of its own.
MORLEY_TEMP_FOODS_MARKER = 'morley_temp_foods_from_mirrabooka_v1'


def seed_morley_temp_foods(db_path: str) -> None:
    """Copy Mirrabooka's food-temperature lists to Morley, once.

    Skips entirely if Morley already has rows, so an admin's own list is never
    replaced; guarded by an audit_log marker so restarts do not re-copy.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (MORLEY_TEMP_FOODS_MARKER,)).fetchone():
            return
        already = conn.execute(
            'SELECT COUNT(*) AS c FROM temp_food_templates WHERE store_id=?',
            (MORLEY_STORE_ID,)).fetchone()['c']
        copied = 0
        if not already:
            rows = conn.execute(
                '''SELECT temp_type, food_order, food_name, food_kind
                   FROM temp_food_templates WHERE store_id=1
                   ORDER BY temp_type, food_order''').fetchall()
            for r in rows:
                conn.execute('''INSERT OR IGNORE INTO temp_food_templates
                    (temp_type, food_order, food_name, food_kind, store_id)
                    VALUES (?,?,?,?,?)''',
                    (r['temp_type'], r['food_order'], r['food_name'],
                     r['food_kind'], MORLEY_STORE_ID))
                copied += 1
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MORLEY_TEMP_FOODS_MARKER,
             f'Copied {copied} food-temperature row(s) from Mirrabooka to Morley'
             + (' (skipped: Morley already had its own list).' if already else '.')))
        conn.commit()
    finally:
        conn.close()


# ── Store profiles (address / phone) ─────────────────────────────────────────
# Reports and order documents print the branch address, but only Subiaco had one
# on the stores row. Fill the blanks once, without touching anything an admin
# has already entered.
STORE_PROFILE_MARKER = 'store_profiles_v1'
STORE_PROFILES = {
    1: {'address': 'Shop MM4/43 Yirrigan Dr, Mirrabooka WA 6061', 'phone': '0449819235'},
    2: {'address': 'Shop 42C/253 Walter Rd W, Morley WA 6062',    'phone': '0449819235'},
    3: {'address': '4A Seddon St, Subiaco WA 6008',               'phone': '0406552462'},
}


def seed_store_profiles(db_path: str) -> None:
    """Backfill each branch's address and phone where they are still blank."""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (STORE_PROFILE_MARKER,)).fetchone():
            return
        filled = 0
        for store_id, profile in STORE_PROFILES.items():
            cur = conn.execute(
                '''UPDATE stores
                   SET address = CASE WHEN COALESCE(address,'')='' THEN ? ELSE address END,
                       phone   = CASE WHEN COALESCE(phone,'')=''   THEN ? ELSE phone   END
                   WHERE id=?''',
                (profile['address'], profile['phone'], store_id))
            filled += cur.rowcount or 0
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (STORE_PROFILE_MARKER, f'Backfilled address/phone on {filled} store row(s).'))
        conn.commit()
    finally:
        conn.close()


# ── Morley checklists, redesigned per the owner's walk-through ───────────────
# Morley runs its own station split: the cashier also makes the drinks (so there
# is no separate Drinks checklist), and the noodle bar is its own station with a
# morning and an afternoon list. Tasks are ordered by how the shift actually
# runs, and near-duplicate steps are merged into one line.
MORLEY_CHECKLIST_V2_MARKER = 'morley_checklists_v2'

MORLEY_V2 = {
    # Cashier + Drink — the cashier station absorbs every drink task.
    'take_order': {
        'opening': [
            'Turn on all lights & equipment — noodle bar, banh mi, pastry and fruit counters, coffee machine & hot-water machine',
            'Uniform check; wear gloves when handling or filling food',
            'Check the POS system — tills and EFTPOS all working',
            'Counter area ready for service; clean the surrounding counter area',
            'Organise the pastry display & set out latte/name labels',
            'Prepare black iced coffee base (at least 2 jars)',
            'Make milk coffee (750 ml black coffee + 1 can condensed milk, then 650 ml fresh milk) — 4–5 jugs weekdays / 6–7 jugs weekend',
            'Wash sugarcane, then make sugarcane juice — 1 jug; if it runs out early, make to order',
            'Make tropical fruit juice (apple + orange, orange peeled) — 1 jug weekdays / 2 jugs weekend; if it runs out early, make to order',
            'Prepare fruit & peel pomelo for the afternoon service',
            'Brew hot tea (¼ cup steeped tea leaves into the thermos, topped with hot water) ready to serve',
            'Label every drink — black coffee, milk coffee, sugarcane juice and fruit juices — with the item name and date',
            'Check coffee, condensed milk & fruit stock',
            'Complete checklists (Food Temperature Records)',
        ],
        'closing': [
            'Collect & clear the fried-food counter; clean the air fryer',
            'Clean & turn off all drink machines — coffee machine, fruit juicer, sugarcane juicer and tea urn',
            'Wash all drink containers & jugs (juice, coffee, sugarcane)',
            'Clean the juice-counter trays, wrap food & refill fruit containers with lids clean and covered',
            'Peel & prepare fruit for tomorrow’s juice: orange, apple, watermelon, etc.',
            'Change the fruit display (Mon, Wed, Fri, Sun)',
            'Set up & check the quality of the fruit juice in the fridge',
            'Check coffee & condensed milk are ready for tomorrow (2 shifts / 2 black coffee)',
            'Clean the counter area & display glass cabinets',
            'Clean the microwave & pastry tray; bag returned pastry and bring it to the counter',
            'Clean Cold Unit 1 (fruit juice), Cold Unit 2 (soft drink), Cold Unit 3 (pastry) & Cold Unit 5 (coffee)',
            'Refill cups, lids, straws, food containers, noodle bar containers, carry bags & cup holders',
            'Refill drinking water & the receipt roll',
            'Final dish check at 4:30 PM (optional)',
            'Buy the items needed that were paid for at the counter',
            'Check the packaging stock to order — every Tuesday afternoon',
            'Check stock — if low, buy at the supermarket (scan the barcode) or record it for the restaurant',
            'Check income & till balance before closing',
            'Dining area & cashier — sweep, put the chairs up and wipe the front of the counters',
            'Close the curtains & tidy the surrounding area',
            'Work area tidy — turn off all lights, gas & equipment',
            'Take photos & send the closing report to the restaurant + cf group: dining area, coffee counter, outdoor drinks fridge, fried food, banh mi, both kitchen sides, bins',
        ],
    },
    # Noodle Bar — its own station, morning and afternoon.
    'noodle_bar': {
        'opening': [
            'Arrive on time; check & clean the display / topping fridge area if needed',
            'Set up the noodle bar — fill items from the freezer & fridge (odourless items and small trays first, then medium, then mixed sizes)',
            'Line every tray with fresh greens & arrange the toppings attractively (photo required)',
            'Check all toppings & sauces — buy more if anything is short',
            'Check every item has its label',
            'Inform the kitchen if anything needs preparing or refilling (boiled egg or beef)',
            'Dry the bowls and make sure they are ready for service',
            'Serve customers & refill toppings when needed',
        ],
        'closing': [
            'Clean the noodle counter & cooking area — wrap all trays; sort meat/fish cake/cheese → freezer, vegetables → cold fridge',
            'Set up the noodle bar for tomorrow — refill items from the freezer & fridge (odourless items and small trays first, then medium, then mixed sizes)',
            'Organise the pastry display & set out latte/name labels; if an item is out of stock, buy it, scan the barcode & photograph the receipt',
            'Check stock levels & fill in the prep list for anything running low',
            'Refill noodles',
            'Put the toppings away properly & clean the topping fridge / display area thoroughly',
        ],
    },
    # Banh Mi — Mirrabooka's list plus the front floor; the dish check moved to
    # the Cashier + Drink closing.
    'banh_mi': {
        'opening': None,      # unchanged from the built-in list
        'closing': 'BANH_MI_CLOSING',
    },
    'chef':       {'opening': None, 'closing': 'CHEF_CLOSING'},
    'grill_beef': {'opening': 'KH_OPENING', 'closing': 'KH_CLOSING'},
}

MORLEY_CHEF_CLOSING = [
    'Marinate chicken & pork for next day following the food preparation timetable',
    'Prepare fish sauce and soy sauce for tomorrow',
    'Prep & store next-day food properly',
    'Clean the grill, oven, stove, gas burners & deep fryer',
    'Clean Cold Unit 6 (soup & rice), Cold Unit 7 (noodle & soup bar), the cold food fridge & the display fridge bar',
    'Clean kitchen areas & equipment',
    'Spray & wash the kitchen floor, including the back floor',
    'All kitchen equipment turned OFF',
]

MORLEY_KH_OPENING = [
    'Roast pork (10-15/day, 15-20 weekends)',
    'Grill chicken (2 trays/day, 3-4 weekends)',
    'Stir-fry beef / pork / tofu',
    'Slice beef ~5 kg for pho & banh mi',
    'Slice pork & char siu meat',
    'Beef soup Tue/Thu/Sat — Char siu Mon/Wed/Fri',
    'Make sure spoons, chopsticks, forks, sauces & napkin boxes are fully stocked',
]

MORLEY_KH_CLOSING = [
    'Check & refill seasonings',
    'Prepare food for next day when time allows',
    'Clean the preparation area',
    'Empty the rubbish bins',
    'Wash the dishes',
    'Sweep the food court area & make sure every dish has been washed',
    'Scrub & clean the kitchen floor area',
]


def _morley_banh_mi_closing(default_closing):
    """Morley's Banh Mi closing: keep the standard list, drop the dish check
    (now done by Cashier + Drink) and add the front floor."""
    out = [t for t in default_closing
           if 'wash dishes' not in t.lower() and 'final dish check' not in t.lower()]
    if not any('front floor' in t.lower() for t in out):
        out.append('Clean front floor')
    return out


def seed_morley_checklists_v2(db_path: str, checklists_defaults: dict) -> None:
    """Apply Morley's redesigned checklists. Store 2 only, one-time."""
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (MORLEY_CHECKLIST_V2_MARKER,)).fetchone():
            return

        named = {
            'CHEF_CLOSING': MORLEY_CHEF_CLOSING,
            'KH_OPENING': MORLEY_KH_OPENING,
            'KH_CLOSING': MORLEY_KH_CLOSING,
            'BANH_MI_CLOSING': _morley_banh_mi_closing(
                checklists_defaults.get('banh_mi', {}).get('closing', [])),
        }

        written = []
        for chk_type, sections in MORLEY_V2.items():
            for section, tasks in sections.items():
                if isinstance(tasks, str):
                    tasks = named[tasks]
                elif tasks is None:
                    # Keep the built-in list, but store it so Morley owns a full
                    # independent copy that admins can edit per branch.
                    tasks = checklists_defaults.get(chk_type, {}).get(section, [])
                conn.execute('''DELETE FROM checklist_task_templates
                    WHERE store_id=? AND chk_type=? AND section=?''',
                    (MORLEY_STORE_ID, chk_type, section))
                for idx, task in enumerate(tasks):
                    conn.execute('''INSERT INTO checklist_task_templates
                        (chk_type, section, task_order, task_name, store_id)
                        VALUES (?,?,?,?,?)''',
                        (chk_type, section, idx, task, MORLEY_STORE_ID))
                written.append(f'{chk_type}/{section}={len(tasks)}')

        # Drinks is folded into Cashier + Drink at Morley — drop its templates.
        conn.execute('''DELETE FROM checklist_task_templates
            WHERE store_id=? AND chk_type=?''', (MORLEY_STORE_ID, 'serve_order'))

        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MORLEY_CHECKLIST_V2_MARKER,
             'Morley checklists v2 — ' + ', '.join(written) + '; serve_order removed.'))
        conn.commit()
    finally:
        conn.close()


# ── Morley staff + branch passwords ──────────────────────────────────────────
# Morley had no staff rows, so every staff dropdown (including the not-in-uniform
# picker) fell back to the built-in list, showing Mirrabooka's names. It also
# shared Mirrabooka's passwords, so either branch could sign into the other.
MORLEY_STAFF_MARKER = 'morley_staff_and_passwords_v1'
MORLEY_STAFF = ['Tốt', 'Hồng', 'Thuỷ', 'Hoàng', 'Sang', 'Huy']
MORLEY_USER_PASSWORD = '5555'
MORLEY_ADMIN_PASSWORD = '5551'


def seed_morley_staff(db_path: str) -> None:
    """Set Morley's staff list to exactly its six people and give the branch its
    own passwords.

    Any other Morley staff row is deactivated rather than deleted, so existing
    checklists and temperature records that reference a name stay readable.
    Runs once (audit_log marker) so later admin edits are never overwritten.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (MORLEY_STAFF_MARKER,)).fetchone():
            return
        for name in MORLEY_STAFF:
            conn.execute('''INSERT INTO staff_members (name, role, active, store_id)
                VALUES (?, '', 1, ?)
                ON CONFLICT(name, store_id) DO UPDATE SET active=1''',
                (name, MORLEY_STORE_ID))
        placeholders = ','.join('?' for _ in MORLEY_STAFF)
        removed = conn.execute(
            f'''UPDATE staff_members SET active=0
                WHERE store_id=? AND active=1 AND name NOT IN ({placeholders})''',
            [MORLEY_STORE_ID] + MORLEY_STAFF).rowcount or 0
        conn.execute('''UPDATE stores SET user_password=?, admin_password=?
                        WHERE id=?''',
                     (MORLEY_USER_PASSWORD, MORLEY_ADMIN_PASSWORD, MORLEY_STORE_ID))
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MORLEY_STAFF_MARKER,
             f'Set Morley staff to {len(MORLEY_STAFF)} member(s) '
             f'({removed} other name(s) deactivated) and applied branch passwords.'))
        conn.commit()
    finally:
        conn.close()


# ── Subiaco staff ────────────────────────────────────────────────────────────
# Subiaco's people came from branch.xlsx, which is kept out of git. Without that
# file (a new database, as on Render) Subiaco had no staff rows, so every staff
# picker fell back to the built-in list: Mirrabooka's names. These are the 13
# people on the old site's Subiaco staff page, with the day each was added.
# Phone numbers are left out on purpose: this code is on GitHub.
SUBIACO_STAFF_MARKER = 'subiaco_staff_v1'
SUBIACO_STAFF = [
    ('DUONG VIET MINH',        'FOH - BOH',  '2026-06-23'),
    ('HUE QUAN DU',            'FOH',        '2026-06-23'),
    ('Kenny',                  '',           '2026-07-31'),
    ('NGUYEN CHU QUOC ANH',    'SUPERVISOR', '2026-06-23'),
    ('NGUYEN MANH ANH DUONNG', 'BOH',        '2026-06-23'),
    ('NGUYEN MINH HIEU',       'BOH - FOH',  '2026-06-23'),
    ('NGUYEN THI MY TRINH',    'FOH',        '2026-06-23'),
    ('Ngoc Thuy Ai Nguyen',    'FOH',        '2026-06-23'),
    ('PHAM TUAN DINH',         'BOH',        '2026-06-23'),
    ('TRAN BAO NGOC',          'FOH',        '2026-06-23'),
    ('Thi Thu Hien Nguyen',    'Foh',        '2026-10-29'),
    ('Wang Cui Yun',           'FOH',        '2026-06-23'),
    ('Yong Tran',              'FOH - BOH',  '2026-06-23'),
]


def seed_subiaco_staff(db_path: str) -> None:
    """Give Subiaco its own staff list.

    Runs once (audit_log marker), so later edits on the Staff page are never undone.
    A name Subiaco already has, in any mix of capitals, is left as it is, and
    nobody is turned off: names typed in by hand stay.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (SUBIACO_STAFF_MARKER,)).fetchone():
            return
        have = {name.strip().lower() for (name,) in conn.execute(
            'SELECT name FROM staff_members WHERE store_id=?', (SUBIACO_STORE_ID,))}
        added = 0
        for name, role, day in SUBIACO_STAFF:
            if name.lower() in have:
                continue
            conn.execute('''INSERT INTO staff_members (name, role, active, store_id, created_at)
                VALUES (?, ?, 1, ?, ?)''', (name, role, SUBIACO_STORE_ID, day + ' 00:00:00'))
            added += 1
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (SUBIACO_STAFF_MARKER, f'Added {added} Subiaco staff member(s).'))
        conn.commit()
    finally:
        conn.close()


# ── Morley packaging (Jaccus Trading) ────────────────────────────────────────
# Morley's own order sheet. Codes match Jaccus product codes so JACCUS_PRICE_DATA
# fills unit size + price; the two Morley-only lines at the end are not in that
# price list yet and are seeded at $0 for an admin to price in the UI.
MORLEY_PACKAGING_MARKER = 'morley_packaging_catalogue_v1'
MORLEY_PACKAGING_DELIVERY_DAYS = 'WED,FRI'
MORLEY_PACKAGING_SUPPLIER = {
    'name': 'Jaccus Trading',
    'email': 'Orders@jaccus.com.au',
    'phone': '08-9248 9668',
    'cc_emails': 'Morley@mcqinternational.com',
    'cafe_name': 'MCQ Vietnamese Street Food — MORLEY',
    'cafe_address': 'Shop 42C/253 Walter Rd W, Morley WA 6062',
    'cafe_contacts': '0449819235',
}

# (product_code, name_en, name_vi, unit, default_qty)
MORLEY_PACKAGING_ITEMS = [
    ('1WFB', 'Tui banh ngot', 'Túi bánh ngọt', 'bag', 0),
    ('KCB-M', 'Hop nho — catering box', 'Hộp nhỏ — catering box', 'carton', 0),
    ('KCBWLid-M', 'Nap hop nho — catering box', 'Nắp hộp nhỏ — catering box', 'carton', 0),
    ('KCB-L', 'Hop lon — catering box', 'Hộp lớn — catering box', 'carton', 0),
    ('KCBWLid-L', 'Nap hop lon — catering box', 'Nắp hộp lớn — catering box', 'carton', 0),
    ('KDTR-4-PLA', 'Hop goi cuon', 'Hộp gỏi cuốn', 'carton', 0),
    ('KDTR-4Lid', 'Nap hop goi cuon', 'Nắp hộp gỏi cuốn', 'carton', 0),
    ('P200', 'Hop nuoc mam', 'Hộp nước mắm', 'carton', 0),
    ('P200Lid', 'Nap hop nuoc mam', 'Nắp hộp nước mắm', 'carton', 0),
    ('Rec1000-PLA-K', 'Hop vuong take away', 'Hộp vuông take away', 'carton', 1),
    ('RecPaper-PPLid', 'Nap hop vuong take away', 'Nắp hộp vuông take away', 'carton', 1),
    ('Rd24-PLA-W', 'Hop soup trang', 'Hộp soup trắng', 'carton', 0),
    ('RdPPLid-115-F', 'Nap hop soup trang', 'Nắp hộp soup trắng', 'carton', 0),
    ('PaperBowl-Extra Large', 'Hop bun heo quay', 'Hộp bún heo quay', 'carton', 3),
    ('BPB-PETLid184', 'Nap hop bun heo quay', 'Nắp hộp bún heo quay', 'carton', 3),
    ('EC-DCC390', 'Ly cafe', 'Ly cà phê', 'carton', 1),
    ('EC-DCC500', 'Ly juice', 'Ly juice', 'carton', 1),
    ('BioBCL-90C-Pulp-F', 'Nap ly', 'Nắp ly', 'carton', 1),
    ('DSPaperBlk', 'Ong hut', 'Ống hút', 'carton', 0),
    ('ChopstickBam', 'Dua', 'Đũa', 'box', 0),
    ('WoodenFrk', 'Nia', 'Nĩa', 'box', 0),
    ('WoodenKnf', 'Dao', 'Dao', 'box', 0),
    ('WoodenSpn', 'Muong', 'Muỗng', 'box', 0),
    ('PulpCSpn', 'Muong soup', 'Muỗng soup', 'box', 0),
    ('NitrileBluPF-Md', 'Glove M — bao tay', 'Găng tay M', 'carton', 0),
    ('NitrileBluPF-Lg', 'Glove L — bao tay', 'Găng tay L', 'carton', 0),
    ('BL82/35', 'Bao rac den', 'Bao rác đen', 'box', 1),
    ('HTSlimline', 'Khan giay lau tay', 'Khăn giấy lau tay', 'carton', 0),
    ('CUP-HOLDER', 'Cup holder', 'Khay đựng ly', 'carton', 0),
    ('Surplus20', 'Nuoc rua chen 20L', 'Nước rửa chén 20L', 'can', 0),
    ('Oven5', 'Nuoc rua lo nuong 5L', 'Nước rửa lò nướng 5L', 'can', 0),
    ('AF44/150', 'Foil — giay bac', 'Giấy bạc', 'each', 4),
    ('CW45/600 Pro', 'Clingwrap 45cm x 600m', 'Màng bọc thực phẩm 45cm x 600m', 'each', 5),
    ('BioR-500Y', '500ml Clear Biocup', 'Cốc Biocup 500ml trong', 'each', 0),
    ('BioC-96D(N)', 'Dome Lid (no hole) for 300-700ml BioCup', 'Nắp vòm BioCup 300-700ml', 'each', 0),
    ('LWGP33x40', 'Wrap banh mi', 'Túi gói bánh mì', 'bag', 5),
    ('Rec500-PLA-K', 'Hop vuong takeaway size nho', 'Hộp vuông takeaway size nhỏ', 'carton', 0),
    ('NapQBES', 'Quilted Brown Express (Tork Xpress Dispenser) Napkin', 'Khăn giấy dispenser Tork Xpress', 'carton', 1),
    ('EC-DC0552', 'Ly tra (Morley)', 'Ly trà — Morley', 'carton', 1),
]


def seed_morley_packaging(db_path: str) -> None:
    """Give Morley its own Jaccus Trading catalogue for packaging orders.

    Morley had no packaging supplier at all, so orders could not be raised for
    that store. Writes only store 2 rows and is guarded by an audit_log marker,
    so later admin edits (prices, quantities, contacts) survive restarts.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (MORLEY_PACKAGING_MARKER,)).fetchone():
            return
        s = MORLEY_PACKAGING_SUPPLIER
        row = conn.execute(
            '''SELECT id FROM packaging_suppliers
               WHERE store_id=? AND lower(name)=lower(?) AND active=1''',
            (MORLEY_STORE_ID, s['name'])).fetchone()
        if row:
            supplier_id = row['id']
            conn.execute('''UPDATE packaging_suppliers
                SET email=?, phone=?, cc_emails=?, delivery_days=?,
                    cafe_name=?, cafe_address=?, cafe_contacts=?
                WHERE id=?''',
                (s['email'], s['phone'], s['cc_emails'], MORLEY_PACKAGING_DELIVERY_DAYS,
                 s['cafe_name'], s['cafe_address'], s['cafe_contacts'], supplier_id))
        else:
            cur = conn.execute('''INSERT INTO packaging_suppliers
                (name, email, phone, cc_emails, delivery_days, cafe_name,
                 cafe_address, cafe_contacts, notes, active, sort_order, store_id)
                VALUES (?,?,?,?,?,?,?,?,'',1,0,?)''',
                (s['name'], s['email'], s['phone'], s['cc_emails'],
                 MORLEY_PACKAGING_DELIVERY_DAYS, s['cafe_name'], s['cafe_address'],
                 s['cafe_contacts'], MORLEY_STORE_ID))
            supplier_id = cur.lastrowid

        priced = unpriced = 0
        for idx, (code, en, vi, unit, qty) in enumerate(MORLEY_PACKAGING_ITEMS):
            unit_measure, unit_price = JACCUS_PRICE_DATA.get(code, ('', 0))
            if unit_price:
                priced += 1
            else:
                unpriced += 1
            existing = conn.execute(
                'SELECT id FROM packaging_items WHERE supplier_id=? AND product_code=?',
                (supplier_id, code)).fetchone()
            if existing:
                conn.execute('''UPDATE packaging_items
                    SET name_en=?, name_vi=?, unit=?, unit_measure=?, unit_price=?,
                        default_qty=?, sort_order=?, active=1
                    WHERE id=?''',
                    (en, vi, unit, unit_measure, unit_price, qty, idx, existing['id']))
            else:
                conn.execute('''INSERT INTO packaging_items
                    (supplier_id, product_code, name_en, name_vi, unit, unit_measure,
                     unit_price, default_qty, sort_order, active)
                    VALUES (?,?,?,?,?,?,?,?,?,1)''',
                    (supplier_id, code, en, vi, unit, unit_measure, unit_price, qty, idx))

        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (MORLEY_PACKAGING_MARKER,
             f'Seeded Morley Jaccus packaging catalogue: {len(MORLEY_PACKAGING_ITEMS)} item(s) '
             f'({priced} priced, {unpriced} awaiting price).'))
        conn.commit()
    finally:
        conn.close()


# Cool Room & Freezer checklist records its temperature in the Equipment
# Temperature Check, so every store needs a Cool Room unit there.
# v2 repairs stores where v1 inserted Cool Room into an empty equipment list:
# equipment_routes only seeds its standard units when a store has ZERO units, so
# adding Cool Room first left those branches with Cool Room as their only unit.
COOL_ROOM_EQUIPMENT_MARKER = 'cool_room_equipment_v2'
COOL_ROOM_EQUIPMENT_NAME = 'Cool Room'


def seed_cool_room_equipment(db_path: str) -> None:
    """Make sure every active store has the standard equipment list plus a Cool
    Room unit, which is where the Cool Room checklist records its temperature.

    Existing units are never touched or renamed: a standard unit is only added
    when the store has none of them, so a branch that deliberately removed one
    keeps its own list.
    """
    from equipment_routes import UNITS_SEED

    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (COOL_ROOM_EQUIPMENT_MARKER,)).fetchone():
            return
        standard = added_cool = 0
        for store in conn.execute('SELECT id FROM stores WHERE active=1 ORDER BY id').fetchall():
            sid = store['id']
            names = {(r['name'] or '').strip().lower() for r in conn.execute(
                'SELECT name FROM equipment_units WHERE store_id=?', (sid,)).fetchall()}
            # Seed the standard units when the store has none of them yet.
            if not any(n.lower() in names for n, _ in UNITS_SEED):
                for i, (name, kind) in enumerate(UNITS_SEED):
                    conn.execute('''INSERT INTO equipment_units
                        (name, kind, sort_order, active, store_id) VALUES (?,?,?,1,?)''',
                        (name, kind, i, sid))
                    standard += 1
            if not any('cool room' in n for n in names):
                nxt = conn.execute(
                    'SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM equipment_units WHERE store_id=?',
                    (sid,)).fetchone()['n']
                conn.execute('''INSERT INTO equipment_units (name, kind, sort_order, active, store_id)
                                VALUES (?, 'cold', ?, 1, ?)''', (COOL_ROOM_EQUIPMENT_NAME, nxt, sid))
                added_cool += 1
        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (COOL_ROOM_EQUIPMENT_MARKER,
             f'Equipment lists checked: added {standard} standard unit(s) and '
             f'{added_cool} Cool Room unit(s).'))
        conn.commit()
    finally:
        conn.close()


def seed_subiaco_merged_checklists(db_path: str, checklists_defaults: dict) -> None:
    """Build Subiaco's combined checklists from its LIVE per-station tasks once.

    For each source station we take Subiaco's own template rows when they exist
    (preserving every admin edit made to date), else that station's built-in
    default list (`checklists_defaults` = CHECKLISTS from app.py — passed in to
    avoid a circular import). Duplicate tasks are dropped case-insensitively so
    the combined lists never repeat a task. Only store 3's cashier_drink /
    kitchenhand_chef rows are written; the old per-station rows stay untouched
    (they're hidden at Subiaco by the CHECKLISTS 'stores' visibility). Guarded
    by an audit_log marker so restarts never overwrite later admin edits.
    """
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    try:
        if conn.execute('SELECT 1 FROM audit_log WHERE action=? LIMIT 1',
                        (SUBIACO_MERGED_MARKER,)).fetchone():
            return

        def effective_tasks(chk_type: str, section: str) -> list[str]:
            rows = conn.execute(
                '''SELECT task_name FROM checklist_task_templates
                   WHERE store_id=? AND chk_type=? AND section=?
                   ORDER BY task_order''',
                (SUBIACO_STORE_ID, chk_type, section)).fetchall()
            if rows:
                return [r['task_name'] for r in rows]
            return list(checklists_defaults.get(chk_type, {}).get(section, []))

        counts = []
        for merged_type, sources in SUBIACO_MERGED_SOURCES.items():
            conn.execute('''DELETE FROM checklist_task_templates
                WHERE store_id=? AND chk_type=?''', (SUBIACO_STORE_ID, merged_type))
            for section in ('opening', 'closing'):
                merged, seen = [], set()
                for source in sources:
                    for task in effective_tasks(source, section):
                        key = ' '.join(task.split()).lower()
                        if key not in seen:
                            seen.add(key)
                            merged.append(task)
                for idx, task in enumerate(merged):
                    conn.execute('''INSERT INTO checklist_task_templates
                        (chk_type, section, task_order, task_name, store_id)
                        VALUES (?,?,?,?,?)''',
                        (merged_type, section, idx, task, SUBIACO_STORE_ID))
                counts.append(f'{merged_type} {section}: {len(merged)}')

        conn.execute('''INSERT INTO audit_log(action, record_type, user_name, details)
            VALUES (?, 'migration', 'system', ?)''',
            (SUBIACO_MERGED_MARKER,
             'Seeded Subiaco combined checklists — ' + '; '.join(counts) + '.'))
        conn.commit()
    finally:
        conn.close()
