"""Signing in through the MCQ Master App, photos at ImageKit, and bringing in old data.

    python3 tests/test_render.py

Runs on throw-away data in a temporary folder; nothing is sent to the real services.
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WEBAPP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'webapp')
sys.path.insert(0, WEBAPP)

FOLDER = tempfile.TemporaryDirectory()
SECRET = 'for-tests-only-' + secrets.token_hex(16)
os.environ.update(MCQ_RESTAURANT_DATA=FOLDER.name, MCQ_RESTAURANT_SSO_SECRET=SECRET,
                  MCQ_MASTER_URL='https://master.example')
for name in ('RENDER', 'MCQ_RESTAURANT_SECRET_KEY', 'IMAGEKIT_URL_ENDPOINT', 'IMAGEKIT_PRIVATE_KEY'):
    os.environ.pop(name, None)      # never the real account

import access
import app as restaurant
import data_import
import email_service
import photo_store

photo_store.UPLOAD_API = photo_store.FILES_API = 'http://127.0.0.1:9/never-the-real-one/'
email_service._brevo_post = lambda *a, **k: (_ for _ in ()).throw(AssertionError('a real email'))
OTHER_SITE = ('https://evil.example', '//evil.example', '/\\evil.example', 'javascript:alert(1)', 'evil', '/a\nb')


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def ticket(secret=SECRET, **changes):
    now = int(time.time())
    payload = {'aud': 'mcq-restaurant', 'sub': 'acct:1001', 'name': 'Test Person', 'super': False,
               'access': {'mirrabooka': 'admin'}, 'iat': now, 'exp': now + 60,
               'nonce': secrets.token_urlsafe(18), **changes}
    body = b64(json.dumps({k: v for k, v in payload.items() if v is not None}).encode())
    return body + '.' + b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())


def browser():
    return restaurant.app.test_client()


def signed_in(sub='acct:1001', **changes):
    client = browser()
    answer = client.post('/sso', data={'ticket': ticket(sub=sub, **changes)})
    assert 'problem' not in answer.location, answer.location
    return client


def a_super():
    return signed_in('super:1', super=True, access={})


def access_changed(sub, stamp=None, secret=SECRET, body=None):
    body = body if body is not None else json.dumps({'sub': sub, 'event': 'access-changed'})
    stamp = str(int(time.time()) if stamp is None else stamp)
    signature = hmac.new(secret.encode(), f'{stamp}.{body}'.encode(), hashlib.sha256).hexdigest()
    return browser().post('/sso/access-changed', data=body, content_type='application/json',
                          headers={'X-MCQ-Timestamp': stamp, 'X-MCQ-Signature': signature})


def rows(sql, *values):
    with closing(restaurant.get_db()) as conn:
        return [dict(r) for r in conn.execute(sql, values).fetchall()]


def every_page():
    """(page, method, address) of every page of the app, with made-up values filled in."""
    for rule in restaurant.app.url_map.iter_rules():
        address = re.sub(r'<int:\w+>', '999999', rule.rule)
        address = address.replace('<week_start>', '2026-06-08').replace('<direction>', 'up')
        address = re.sub(r'<(path:)?\w+>', 'x', address)
        for method in rule.methods & {'GET', 'POST'}:
            yield rule.endpoint, method, address


class Tickets(unittest.TestCase):
    def refused(self, problem, sent):
        client = browser()
        answer = client.post('/sso', data={'ticket': sent})
        self.assertEqual(answer.location, f'/login?problem={problem}')
        self.assertEqual(client.get('/staff').status_code, 302)
        self.assertIn(access.MESSAGES[problem].encode(), client.get(answer.location).data)

    def test_good_ticket(self):
        client = browser()
        answer = client.post('/sso', data={'ticket': ticket()})
        self.assertEqual((answer.status_code, answer.location), (303, '/'))
        cookie = answer.headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Lax', cookie)
        self.assertEqual(client.get('/staff').status_code, 200)

    def test_forged(self):
        body, signature = ticket().split('.')
        payload = json.loads(access._unb64(body))
        payload['super'] = True
        for sent in ('', '.', 'x', 'x.y', body, body + '.', f'{body}.{signature}x', 'é.é',
                     b64(json.dumps(payload).encode()) + '.' + signature,
                     ticket(secret='another-secret-another-secret-another')):
            self.refused('invalid', sent)

    def test_wrong_content(self):
        for changes in ({'aud': 'mcq-devops'}, {'aud': None}, {'sub': ''}, {'sub': 1001}, {'sub': None},
                        {'nonce': 'short'}, {'nonce': None}, {'iat': 'x'}, {'exp': None}):
            self.refused('invalid', ticket(**changes))

    def test_time(self):
        now = int(time.time())
        for iat, exp in ((now - 120, now - 60), (now - 60, now), (now + 90, now + 150), (now, now + 9999),
                         (now - 9999, now + 60), (now, now)):
            self.refused('expired', ticket(iat=iat, exp=exp))

    def test_works_once_even_at_the_same_moment(self):
        sent, answers = ticket(sub='acct:race'), []
        threads = [threading.Thread(target=lambda: answers.append(
            browser().post('/sso', data={'ticket': sent}).location)) for _ in range(8)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(sorted(answers), ['/'] + ['/login?problem=expired'] * 7)

    def test_no_access(self):
        for given in ({}, None, 'mirrabooka', ['mirrabooka'], {'perth': 'admin'}, {'mirrabooka': 'owner'},
                      {'mirrabooka': None}):
            self.refused('no_access', ticket(access=given))
        self.refused('no_access', ticket(super='true', access={}))

    def test_a_refused_ticket_signs_out(self):
        client = signed_in()
        client.post('/sso', data={'ticket': 'x'})
        self.assertEqual(client.get('/').status_code, 302)

    def test_not_set_up(self):
        good = ticket()
        try:
            for value in ('', 'short'):
                os.environ['MCQ_RESTAURANT_SSO_SECRET'] = value
                self.refused('not_ready', good)
                self.assertEqual(access_changed('acct:1').status_code, 503)
        finally:
            os.environ['MCQ_RESTAURANT_SSO_SECRET'] = SECRET

    def test_next_page(self):
        answer = browser().post('/sso', data={'ticket': ticket(), 'next': '/orders/new'})
        self.assertEqual(answer.location, '/orders/new')
        for bad in OTHER_SITE:
            answer = browser().post('/sso', data={'ticket': ticket(), 'next': bad})
            self.assertEqual(answer.location, '/', bad)


class Access(unittest.TestCase):
    def test_nothing_without_signing_in(self):
        for page, method, address in every_page():
            if page in access.OPEN_PAGES:
                continue
            answer = browser().open(address, method=method)
            self.assertEqual(answer.status_code, 302, (method, address))
            self.assertRegex(answer.location, r'^/login(\?|$)', (method, address))

    def test_nothing_before_a_shop_is_chosen(self):
        client = signed_in('acct:undecided', access={'morley': 'admin', 'subiaco': 'staff'})
        for page, method, address in every_page():
            if page in access.OPEN_PAGES or page == 'access.choose_shop':
                continue
            answer = client.open(address, method=method)
            self.assertEqual(answer.status_code, 302, (method, address))
            self.assertRegex(answer.location, r'^/choose-shop(\?|$)', (method, address))

    def test_the_shop_passwords_are_off(self):
        stores = rows('SELECT * FROM stores')
        self.assertEqual([s['code'] for s in stores], list(access.SHOPS))
        client = browser()
        for pw in {restaurant.SUPER_ADMIN_PASSWORD, *(s['admin_password'] for s in stores)}:
            for mode in ('user', 'admin', 'super_admin'):
                client.post('/login', data={'mode': mode, 'branch': 'mirrabooka', 'password': pw})
                self.assertEqual(client.get('/').status_code, 302)
        self.assertNotIn(b'type="password"', client.get('/login').data)

    def test_each_person_lands_in_their_shop(self):
        for store_id, shop, name in ((1, 'mirrabooka', 'Mirrabooka'), (2, 'morley', 'Morley'), (3, 'subiaco', 'Subiaco')):
            client = signed_in('acct:' + shop, access={shop: 'staff'})
            with client.session_transaction() as s:
                self.assertEqual((s['store_id'], s['store_code'], s['branch'], s['role']), (store_id, shop, name, 'user'))
            page = client.get('/').get_data(as_text=True)
            self.assertIn(f'MCQ {name}</span>', page)
            self.assertNotIn('Change shop', page)

    def test_levels(self):
        answers = {}
        for level in ('staff', 'kitchen', 'admin'):
            client = signed_in('acct:' + level, access={'subiaco': level})
            answers[level] = [client.get(page).status_code for page in
                              ('/staff', '/manager', '/admin/email-settings', '/orders/kitchen', '/super/import-data')]
        self.assertEqual(answers['admin'], [200, 200, 200, 200, 403])
        self.assertEqual(answers['staff'][1:3] + answers['staff'][4:], [403, 403, 403])
        self.assertEqual(answers['kitchen'][1:3], [403, 403])
        answer = browser().post('/sso', data={'ticket': ticket(access={'morley': 'kitchen'})})
        self.assertEqual(answer.location, '/orders/kitchen')

    def test_several_shops(self):
        client = browser()
        answer = client.post('/sso', data={'next': '/staff', 'ticket': ticket(
            sub='acct:mixed', access={'morley': 'admin', 'subiaco': 'staff'})})
        self.assertEqual(answer.location, '/choose-shop?next=/staff')
        page = client.get(answer.location).get_data(as_text=True)
        self.assertIn('MCQ Morley', page)
        self.assertNotIn('Mirrabooka', page)
        self.assertEqual(client.post('/choose-shop', data={'shop': 'mirrabooka'}).status_code, 403)
        self.assertEqual(client.get('/staff').status_code, 302)
        self.assertEqual(client.post('/choose-shop', data={'shop': 'morley', 'next': '/staff'}).location, '/staff')
        self.assertIn('Change shop', client.get('/').get_data(as_text=True))
        for _ in range(2):      # going back and forth must not carry the level along
            client.post('/choose-shop', data={'shop': 'morley'})
            self.assertEqual(client.get('/manager').status_code, 200)
            client.post('/choose-shop', data={'shop': 'subiaco'})
            self.assertEqual(client.get('/manager').status_code, 403)
        for bad in OTHER_SITE:
            self.assertEqual(client.post('/choose-shop', data={'shop': 'morley', 'next': bad}).location, '/', bad)

    def test_super(self):
        client = browser()
        answer = client.post('/sso', data={'ticket': ticket(sub='super:1', super=True, access={})})
        self.assertEqual(answer.location, '/')
        page = client.get('/').get_data(as_text=True)
        for text in ('All Stores', 'MCQ Mirrabooka', 'MCQ Morley', 'MCQ Subiaco', 'Bring in old data'):
            self.assertIn(text, page)
        for store_id in (1, 2, 3):
            client.get(f'/super/set-store?store={store_id}')
            for address in ('/', '/manager', '/staff', '/packaging', '/orders/'):
                self.assertEqual(client.get(address, follow_redirects=True).status_code, 200, address)

    def test_time_out(self):
        for field, hours in (('last_activity', 1.1), ('login_ts', 9)):
            client = signed_in()
            with client.session_transaction() as s:
                s[field] = (datetime.now() - timedelta(hours=hours)).isoformat(timespec='seconds')
            client.get('/orders/kitchen/data')          # in the background: nobody sees this answer
            page = client.get('/staff', follow_redirects=True).get_data(as_text=True)
            self.assertIn('https://master.example/#signout', page)
            self.assertIn('Please sign in again', page)
            client.post('/sso', data={'ticket': ticket()})
            self.assertNotIn('Please sign in again', client.get('/login').get_data(as_text=True))

    def test_link_from_an_email(self):
        answer = browser().get('/prep/weekly/2026-12-21?x=1')
        page = browser().get(answer.location).get_data(as_text=True)
        self.assertIn('https://master.example/go/restaurant?next=/prep/weekly/2026-12-21%3Fx%3D1', page)

    def test_sign_out(self):
        client = signed_in()
        self.assertEqual(client.get('/logout').location, 'https://master.example/#signout')
        self.assertEqual(client.get('/').status_code, 302)


class AccessChanged(unittest.TestCase):
    def test_ends_the_session(self):
        now = int(time.time())
        client = signed_in('acct:changed', iat=now - 5, exp=now + 55)
        other = signed_in('acct:not-changed', iat=now - 5, exp=now + 55)
        self.assertEqual(access_changed('acct:changed').status_code, 200)
        self.assertEqual(client.get('/').location, '/login?problem=changed')
        self.assertEqual(other.get('/staff').status_code, 200)
        # A ticket from before the change still carries the old access.
        answer = browser().post('/sso', data={'ticket': ticket(sub='acct:changed', iat=now - 5, exp=now + 55)})
        self.assertEqual(answer.location, '/login?problem=expired')

    def test_repeats_do_not_sign_out_again(self):
        now = int(time.time())
        self.assertEqual(access_changed('acct:repeat', now - 10).status_code, 200)
        client = signed_in('acct:repeat')
        for stamp in (now - 10, now - 40, now - 10):
            self.assertEqual(access_changed('acct:repeat', stamp).status_code, 200)
        self.assertEqual(client.get('/staff').status_code, 200)

    def test_refused(self):
        now = int(time.time())
        client = signed_in('acct:stays')
        self.assertEqual(access_changed('acct:stays', secret='another-secret-another-secret-another').status_code, 401)
        for stamp in (now - 400, now + 400, 'x', '', '²'):
            self.assertEqual(access_changed('acct:stays', stamp).status_code, 401, stamp)
        for body in ('', '[]', '{}', '{"sub": 5}', 'null'):
            self.assertEqual(access_changed('', body=body).status_code, 400, body)
        self.assertEqual(client.get('/staff').status_code, 200)


class OneWayIn(unittest.TestCase):
    def test_no_face_id_here(self):
        """The main app has its own; a second one here would be a way around it."""
        self.assertNotIn('Face ID', browser().get('/login').get_data(as_text=True))
        for client in (browser(), signed_in(), a_super()):
            for page, method, address in every_page():
                if page.startswith('webauthn.'):
                    self.assertIn(client.open(address, method=method).status_code, (302, 404), address)
        self.assertEqual(signed_in().get('/webauthn/manage').status_code, 404)
        self.assertNotIn('/webauthn/', signed_in().get('/').get_data(as_text=True))

    def test_the_only_open_pages(self):
        """Whoever adds one here should have to think about it."""
        self.assertEqual(access.OPEN_PAGES - {'static', 'login_page', 'logout'},
                         {'access.sign_in', 'access.sign_in_page', 'access.access_changed',     # signed by the main app
                          'cron_daily_digest', 'cron_superadmin_digest'})                       # with their own key


class ImageKit(BaseHTTPRequestHandler):
    """A stand-in for ImageKit, as strict as the real one about keys and signatures."""
    key = 'private_for_tests'
    files, sent, deleted, down, slow = {}, [], [], False, 0

    def answer(self, status, body=b''):
        self.send_response(status)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if ImageKit.down:
            self.answer(503, b'down')
        elif self.headers['Authorization'] != 'Basic ' + base64.b64encode(f'{self.key}:'.encode()).decode():
            self.answer(401)
        else:
            return True

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        if not self.allowed():
            return
        boundary = self.headers['Content-Type'].split('boundary=')[1].encode()
        fields = {}
        for part in body.split(b'--' + boundary)[1:-1]:
            head, value = part[2:-2].split(b'\r\n\r\n', 1)
            fields[re.search(rb'name="(\w+)"', head).group(1).decode()] = value
        time.sleep(ImageKit.slow)
        where = fields['folder'].decode() + '/' + fields['fileName'].decode()
        self.files[where] = (f'id-{len(self.sent)}', fields)
        self.sent.append(where)
        self.answer(200, json.dumps({'fileId': self.files[where][0], 'url': photo_store.ENDPOINT + where}).encode())

    def do_GET(self):
        address, _, signature = self.path.partition('&ik-t=')
        expires, _, signature = signature.partition('&ik-s=')
        path = address.removeprefix('/account/')
        expected = hmac.new(self.key.encode(), (path + expires).encode(), hashlib.sha1).hexdigest()
        file = self.files.get('/' + path.partition('?')[0])
        if ImageKit.down:
            self.answer(503)
        elif signature != expected or int(expires) < time.time() or not path.endswith('?tr=orig-true'):
            self.answer(401)
        else:
            self.answer(*(200, file[1]['file']) if file else (404,))

    def do_DELETE(self):
        if self.allowed():
            file_id = self.path.rsplit('/', 1)[1]
            self.deleted.append(file_id)
            found = [w for w, (i, _) in self.files.items() if i == file_id]
            for where in found:
                del self.files[where]
            self.answer(204 if found else 404)

    def log_message(self, *_):
        pass


class Photos(unittest.TestCase):
    kind = 'banh_mi'

    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), ImageKit)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.address = f'http://127.0.0.1:{cls.server.server_port}'
        photo_store._start_thread = lambda: None        # the tests decide when to sync
        photo_store.SETTLE = -1

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        photo_store.ENDPOINT = photo_store.PRIVATE_KEY = ''

    def setUp(self):
        photo_store.ENDPOINT, photo_store.PRIVATE_KEY = self.address + '/account', ImageKit.key
        photo_store.UPLOAD_API, photo_store.FILES_API = self.address + '/upload', self.address + '/files/'
        photo_store.LOCAL_LIMIT = 500 * 1024 * 1024
        ImageKit.files.clear(); ImageKit.sent.clear(); ImageKit.deleted.clear()
        ImageKit.down, ImageKit.slow = False, 0
        with closing(photo_store._conn()) as conn, conn:
            conn.execute('DELETE FROM stored_photos')
        self.clear_folder()
        self.client = signed_in('acct:photos', access={'morley': 'admin'})

    def clear_folder(self):
        for f in photo_store._local_files():
            os.remove(f.path)

    def hand_in(self, photos=1, day=None, size=(900, 700)):
        from PIL import Image
        data = {'responsible': 'Test', 'submitted_by': 'Test', 'section': 'closing',
                'date': (day or date.today()).isoformat()}
        for n in range(photos):
            picture = io.BytesIO()
            Image.effect_noise(size, 60).convert('RGB').save(picture, 'JPEG')
            picture.seek(0)
            data[f'photo_{n}'] = (picture, f'phone{n}.jpg')
        answer = self.client.post(f'/checklist/{self.kind}/save', data=data, content_type='multipart/form-data')
        self.assertEqual(answer.status_code, 302, answer.data[:300])
        self.assertIn('saved=1', answer.location)
        return [r['filename'] for r in rows("""SELECT p.filename FROM checklist_photos p
            JOIN checklist_sessions s ON s.id=p.session_id
            WHERE s.date=? AND s.type=? AND s.store_id=2 ORDER BY p.photo_number""",
            data['date'], self.kind)]

    def view(self, name):
        with self.client.get('/photo/' + name) as answer:
            return answer.status_code, answer.data

    def test_goes_to_imagekit_private_and_comes_back_unchanged(self):
        name, = self.hand_in()
        before = self.view(name)
        self.assertEqual((before[0], photo_store.usage()['waiting']), (200, 1))
        photo_store.sync()
        self.assertEqual(ImageKit.sent, ['/mcq-restaurant/' + name])
        self.assertEqual(ImageKit.files[ImageKit.sent[0]][1]['isPrivateFile'], b'true')
        photo_store.sync()
        self.assertEqual(len(ImageKit.sent), 1)
        self.clear_folder()
        self.assertEqual(self.view(name), before)
        self.assertEqual(photo_store.usage(), {'count': 1, 'bytes': len(before[1]), 'waiting': 0})

    def test_accepted_while_imagekit_is_down(self):
        ImageKit.down = True
        names = self.hand_in(5)
        photo_store.sync()
        self.assertEqual((ImageKit.sent, photo_store.usage()['waiting']), ([], 5))
        self.assertEqual(self.view(names[0])[0], 200)
        ImageKit.down = False
        photo_store.sync()
        self.assertEqual((len(ImageKit.sent), photo_store.usage()['waiting']), (5, 0))

    def test_without_keys_everything_stays_here(self):
        photo_store.ENDPOINT = ''
        name, = self.hand_in()
        self.assertEqual(self.view(name)[0], 200)
        photo_store.remove(name)
        self.assertEqual((ImageKit.sent, self.view(name)[0]), ([], 404))
        with closing(photo_store._conn()) as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM stored_photos').fetchone()[0], 0)

    def test_new_photos_replace_the_old_ones(self):
        old = self.hand_in(2)
        photo_store.sync()
        new = self.hand_in(1)
        photo_store.sync()
        self.assertEqual(list(ImageKit.files), ['/mcq-restaurant/' + new[0]])
        self.assertEqual([self.view(n)[0] for n in old + new], [404, 404, 200])

    def test_deleting_a_checklist_deletes_its_photos(self):
        day = date.today() - timedelta(days=3)
        self.hand_in(2, day)
        photo_store.sync()
        sid = rows('SELECT id FROM checklist_sessions WHERE date=? AND store_id=2', day.isoformat())[0]['id']
        self.client.post(f'/admin/delete/checklist/{sid}')
        photo_store.sync()
        self.assertEqual((ImageKit.files, len(ImageKit.deleted), photo_store.usage()['count']), ({}, 2, 0))

    def test_removed_while_on_its_way(self):
        name, = self.hand_in()
        ImageKit.slow = 0.5
        sending = threading.Thread(target=photo_store.sync)
        sending.start()
        time.sleep(0.2)
        photo_store.remove(name)
        sending.join()
        photo_store.sync()
        self.assertEqual((len(ImageKit.sent), ImageKit.files), (1, {}))
        self.assertEqual(self.view(name)[0], 404)

    def test_two_workers_do_not_send_a_photo_twice(self):
        self.hand_in(6)
        ImageKit.slow = 0.05
        workers = [threading.Thread(target=photo_store.sync) for _ in range(3)]
        for w in workers: w.start()
        for w in workers: w.join()
        self.assertEqual(len(ImageKit.sent), 6)

    def test_the_folder_does_not_fill_up(self):
        names = self.hand_in(6)
        for age, name in enumerate(names):
            os.utime(os.path.join(photo_store.UPLOAD_FOLDER, name), (1000 - age,) * 2)
        photo_store.LOCAL_LIMIT = photo_store.usage()['bytes'] // 2
        ImageKit.down = True
        photo_store.sync()
        self.assertEqual(len(photo_store._local_files()), 6)        # nothing that is not at ImageKit
        ImageKit.down = False
        photo_store.sync()
        left = {f.name for f in photo_store._local_files()}
        self.assertTrue(0 < len(left) < 4, left)
        self.assertEqual(left, set(names[:len(left)]))              # the newest
        self.assertEqual({self.view(n)[0] for n in names}, {200})

    def test_reports_and_exports_get_old_photos_back(self):
        self.hand_in(2)
        photo_store.sync()
        day = date.today().isoformat()
        sid = rows('SELECT id FROM checklist_sessions WHERE date=? AND type=? AND store_id=2', day, self.kind)[0]['id']
        for address in (f'/export/checklist/{sid}/pdf', f'/export/checklist/{sid}/excel',
                        f'/whatsapp/pdf?date={day}&period=closing',
                        f'/whatsapp/checklist/{sid}.png'):
            sizes = []
            for gone in (False, True):
                self.clear_folder()
                if gone:
                    ImageKit.down = True
                with self.client.get(address) as answer:
                    self.assertEqual(answer.status_code, 200, address)
                    sizes.append(len(answer.data))
                ImageKit.down = False
                import whatsapp_share
                whatsapp_share._PDF_CACHE.clear(); whatsapp_share._PDF_PHOTO_CACHE.clear()
            self.assertGreater(sizes[0], sizes[1] + 20000, address)

    def test_the_staff_chart_stays_here(self):
        chart = os.path.join(photo_store.UPLOAD_FOLDER, 'staff_structure_current.png')
        self.assertTrue(os.path.exists(chart))
        photo_store.sync()
        self.assertEqual(ImageKit.sent, [])

    def test_a_visitor_cannot_fetch_photos_or_other_files(self):
        name, = self.hand_in()
        self.assertEqual(browser().get('/photo/' + name).status_code, 302)
        for address in ('/photo/../access.db', '/photo/..%2Faccess.db', '/photo/.', '/photo/..'):
            self.assertEqual(self.client.get(address).status_code, 404, address)


class OldData(unittest.TestCase):
    """The upload page for the old site's database."""
    def old_site(self, change=lambda conn: None):
        """A database as another copy of the app makes it, with one checklist of its own."""
        path = os.path.join(FOLDER.name, f'old-{secrets.token_hex(4)}.db')
        with closing(restaurant.get_db()) as live, closing(sqlite3.connect(path)) as conn, conn:
            live.backup(conn)
            conn.execute('DELETE FROM checklist_sessions')
            conn.execute("""INSERT INTO checklist_sessions (type, section, date, store_id)
                            VALUES ('banh_mi', 'opening', '2026-01-05', 3)""")
            conn.execute("UPDATE email_settings SET enabled=1, base_url='https://old.example'")
            change(conn)
        self.addCleanup(os.remove, path)
        return path

    def upload(self, path, client=None, confirm='replace', **more):
        with open(path, 'rb') as f:
            return (client or a_super()).post('/super/import-data', content_type='multipart/form-data', data={
                'database': (f, 'mcq_restaurant.db'), 'confirm': confirm, **more}, follow_redirects=True)

    def test_replaces_the_data(self):
        page = self.upload(self.old_site(), emails_off='on').get_data(as_text=True)
        self.assertIn('The data was brought in', page)
        self.assertIn('2026-01-05', page)
        self.assertEqual(rows('SELECT date, store_id FROM checklist_sessions'), [{'date': '2026-01-05', 'store_id': 3}])
        self.assertEqual({(r['enabled'], r['base_url']) for r in rows('SELECT * FROM email_settings')}, {(0, 'http://localhost')})
        self.assertEqual([f for f in os.listdir(FOLDER.name) if f.startswith('import-')], [])
        self.upload(self.old_site())
        self.assertEqual({r['enabled'] for r in rows('SELECT * FROM email_settings')}, {1})

    def test_an_older_version_is_brought_up_to_date(self):
        def june(conn):     # before there were branches
            conn.execute('DROP TABLE stores')
            conn.execute('DROP TABLE pate_receipts')
        self.assertIn('The data was brought in', self.upload(self.old_site(june)).get_data(as_text=True))
        self.assertEqual([r['code'] for r in rows('SELECT code FROM stores ORDER BY id')], list(access.SHOPS))
        self.assertEqual(rows('SELECT COUNT(*) AS c FROM pate_receipts'), [{'c': 0}])

    def test_keeps_the_last_three_copies(self):
        for n in range(5):
            os.makedirs(data_import.BACKUPS, exist_ok=True)
            open(os.path.join(data_import.BACKUPS, f'before-import-2026010{n}-000000.db'), 'w').close()
        self.upload(self.old_site())
        copies = sorted(os.listdir(data_import.BACKUPS))
        self.assertEqual(len(copies), 3)
        with closing(sqlite3.connect(os.path.join(data_import.BACKUPS, copies[-1]))) as conn:
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')

    def test_refused(self):
        before = rows('SELECT * FROM checklist_sessions')
        good = self.old_site()
        bad = os.path.join(FOLDER.name, 'bad.db')
        self.addCleanup(os.remove, bad)
        with open(good, 'rb') as f:
            data = f.read()
        for content in (b'', b'PK not a database', data[:len(data) // 2], data[:16] + b'x' * 5000):
            with open(bad, 'wb') as f:
                f.write(content)
            self.assertIn('Nothing was changed', self.upload(bad).get_data(as_text=True))
        os.remove(bad)
        with closing(sqlite3.connect(bad)) as conn:
            conn.execute('CREATE TABLE tasks (id)')
        self.assertIn('another app', self.upload(bad).get_data(as_text=True))
        self.assertIn('type REPLACE', self.upload(good, confirm='').get_data(as_text=True))
        self.assertEqual(self.upload(good, client=signed_in()).status_code, 403)
        self.assertEqual(rows('SELECT * FROM checklist_sessions'), before)
        self.assertEqual([f for f in os.listdir(FOLDER.name) if f.startswith('import-')], [])

    def test_others_keep_working_meanwhile(self):
        path, client, seen, done = self.old_site(), signed_in(), [], threading.Event()
        def visit():
            while not done.is_set():
                seen.append(client.get('/staff').status_code)
        visitor = threading.Thread(target=visit)
        visitor.start()
        self.upload(path)
        done.set(); visitor.join()
        self.assertEqual(set(seen), {200})


class NoodleBar(unittest.TestCase):
    """A food temperature record that only Morley keeps."""
    @classmethod
    def setUpClass(cls):
        cls.morley = signed_in('acct:noodle', access={'morley': 'admin'})
        cls.others = {shop: signed_in('acct:noodle-' + shop, access={shop: 'admin'}) for shop in ('mirrabooka', 'subiaco')}
        cls.day = '2026-10-05'

    def save(self, client, temps, day=None):
        data = {'date': day or self.day, 'recorded_by': 'Test'}
        data.update({f'c1_temp_{i}': str(t) for i, t in enumerate(temps)})
        return client.post('/temperature/noodle_bar/save', data=data)

    def test_morley_fills_it_in(self):
        self.assertIn('/temperature/noodle_bar', self.morley.get('/').get_data(as_text=True))
        page = self.morley.get('/temperature/noodle_bar').get_data(as_text=True)
        for food in restaurant.TEMPERATURES['noodle_bar']['foods']:
            self.assertEqual(food['kind'], 'cold')
            self.assertIn(food['name'].replace('&', '&amp;'), page)
        self.assertNotIn('kind-hot"', page)
        answer = self.save(self.morley, [3, 4, 5, 2, 9, 1])
        self.assertEqual(answer.status_code, 302)
        row, = rows("SELECT * FROM temp_sessions WHERE type='noodle_bar' AND date=?", self.day)
        self.assertEqual(row['store_id'], 2)
        view = self.morley.get(f"/temperature/view/{row['id']}").get_data(as_text=True)
        self.assertIn('Noodle Bar Food Temperature Record', view)
        self.assertIn('Noodle Bar', self.morley.get('/history').get_data(as_text=True))

    def test_the_other_shops_do_not_have_it(self):
        for shop, client in self.others.items():
            self.assertNotIn('/temperature/noodle_bar', client.get('/').get_data(as_text=True), shop)
            self.assertEqual(client.get('/temperature/noodle_bar').location, '/', shop)
            self.assertEqual(self.save(client, [3], '2026-10-06').location, '/', shop)
            for action, more in (('add', {'name': 'x'}), ('update', {'name': 'x', 'order': 0}), ('delete', {'order': 0})):
                answer = client.post('/admin/temperature-food/' + action, data={'temp_type': 'noodle_bar', **more})
                self.assertEqual(answer.status_code, 400, (shop, action))
        self.assertEqual(rows("SELECT * FROM temp_sessions WHERE type='noodle_bar' AND store_id<>2"), [])
        self.assertEqual(rows("SELECT * FROM temp_food_templates WHERE temp_type='noodle_bar' AND store_id<>2"), [])

    def test_an_admin_can_change_the_list(self):
        add = lambda **d: self.morley.post('/admin/temperature-food/' + d.pop('action'), data={'temp_type': 'noodle_bar', **d})
        self.assertEqual(add(action='add', name='Pickles').status_code, 200)
        mine = rows("SELECT food_name, food_kind FROM temp_food_templates WHERE temp_type='noodle_bar' ORDER BY food_order")
        self.assertEqual([m['food_name'] for m in mine],
                         [f['name'] for f in restaurant.TEMPERATURES['noodle_bar']['foods']] + ['Pickles'])
        self.assertEqual({m['food_kind'] for m in mine}, {'cold'})
        add(action='delete', order=6)
        restaurant.prepare_database()       # a restart does not bring anything back or to another shop
        self.assertEqual(rows("SELECT store_id, COUNT(*) AS c FROM temp_food_templates WHERE temp_type='noodle_bar' GROUP BY 1"),
                         [{'store_id': 2, 'c': 6}])

    def test_counts_and_reports(self):
        missing = lambda client: int(re.search(r'(\d+) temperature record\(s\) not yet', client.get('/').get_data(as_text=True))[1])
        self.assertEqual([missing(self.morley)] + [missing(c) for c in self.others.values()], [4, 3, 3])
        day = '2026-10-07'
        self.save(self.morley, [3, 8], day)
        for store_id, expected in ((1, 3), (2, 4), (3, 3)):
            digest = email_service.collect_daily_digest(day, restaurant.CHECKLISTS, restaurant.TEMPERATURES, {}, store_id=store_id)
            self.assertEqual((digest['temp_expected'], len(digest['temp_matrix'])), (expected, expected))
            self.assertEqual(digest['temp_count'], 1 if store_id == 2 else 0)
        import fitz, whatsapp_share
        for store_id in (1, 2, 3):
            with restaurant.app.test_request_context():
                pdf = whatsapp_share.build_daily_pdf(day, 'opening', store_id=store_id)
            text = '\n'.join(page.get_text() for page in fitz.open(stream=pdf, filetype='pdf'))
            self.assertEqual('NOODLE BAR' in text, store_id == 2, store_id)
            self.assertIn('BANH MI', text)
            self.assertEqual('Cooked Meat Toppings' in text, store_id == 2)

    def test_a_super_sees_it_in_the_all_shops_view(self):
        client = a_super()
        page = client.get('/').get_data(as_text=True)
        self.assertIn('/temperature/noodle_bar', page)              # the menu offers it
        # but the day shown on the dashboard is the Super's first shop, Mirrabooka, which has none
        self.assertNotIn('Noodle Bar Food Temperature Record', page)
        self.assertNotIn('Noodle Bar &deg;C', page)
        client.get('/super/set-store?store=1')
        self.assertNotIn('/temperature/noodle_bar', client.get('/').get_data(as_text=True))
        client.get('/super/set-store?store=2')
        self.assertEqual(client.get('/temperature/noodle_bar').status_code, 200)


class SubiacoStaff(unittest.TestCase):
    """On a new database Subiaco gets its own people, not Mirrabooka's."""
    # The temporary birthdays and gifts on the old site's Subiaco staff page.
    OLD_SITE_BIRTHDAYS = {
        'Kenny': ('2000-12-22', 'Dessert box'), 'TRAN BAO NGOC': ('2000-12-22', 'Dessert box'),
        'NGUYEN CHU QUOC ANH': ('2000-01-01', 'MCQ meal voucher'),
        'NGUYEN THI MY TRINH': ('2000-01-01', 'MCQ meal voucher'),
        'DUONG VIET MINH': ('2000-02-08', 'Coffee and pastry pack'),
        'HUE QUAN DU': ('2000-02-08', 'Coffee and pastry pack'),
        'NGUYEN MANH ANH DUONNG': ('2000-05-01', 'Team lunch shout'),
        'PHAM TUAN DINH': ('2000-06-08', 'Dessert box'), 'Wang Cui Yun': ('2000-06-08', 'Dessert box'),
        'NGUYEN MINH HIEU': ('2000-07-15', 'MCQ meal voucher'),
        'Ngoc Thuy Ai Nguyen': ('2000-09-01', 'Birthday cake'),
        'Thi Thu Hien Nguyen': ('2000-11-15', 'Team lunch shout'),
        'Yong Tran': ('2000-11-15', 'Team lunch shout'),
    }

    def subiaco(self):
        return rows("SELECT name, role, substr(created_at, 1, 10) AS added FROM staff_members "
                    "WHERE store_id=3 AND active=1 ORDER BY name")

    def test_the_list_is_the_old_sites(self):
        from branch_seed import SUBIACO_STAFF
        self.assertEqual([(r['name'], r['role'], r['added']) for r in self.subiaco()], SUBIACO_STAFF)
        client = signed_in('acct:subiaco-staff', access={'subiaco': 'admin'})
        mirrabooka = [r['name'] for r in rows('SELECT name FROM staff_members WHERE store_id=1')]
        for page in ('/staff', '/temperature/chef', '/checklist/banh_mi', '/api/staff'):
            text = client.get(page).get_data(as_text=True)
            for name, _, _ in SUBIACO_STAFF:
                self.assertIn(name, text, page)
            for name in mirrabooka:
                self.assertNotIn(name, text, page)
        self.assertEqual(client.get('/admin/birthdays').status_code, 200)
        made = {r['staff_name']: (r['birthday'], r['favorite_gift'])
                for r in rows('SELECT * FROM staff_birthdays WHERE store_id=3')}
        self.assertEqual(made, self.OLD_SITE_BIRTHDAYS)
        self.assertIn('Kenny', client.get('/staff').get_data(as_text=True).split('Staff Birthdays')[1])

    def test_only_once(self):
        before = {s: rows('SELECT name FROM staff_members WHERE store_id=? ORDER BY name', s) for s in (1, 2)}
        with closing(restaurant.get_db()) as conn, conn:
            conn.execute("DELETE FROM staff_members WHERE store_id=3 AND name='Yong Tran'")
            conn.execute("INSERT INTO staff_members (name, role, store_id) VALUES ('New Person', 'FOH', 3)")
        restaurant.prepare_database()       # a restart
        names = [r['name'] for r in self.subiaco()]
        self.assertNotIn('Yong Tran', names)
        self.assertIn('New Person', names)
        self.assertEqual(len(names), 13)
        self.assertEqual({s: rows('SELECT name FROM staff_members WHERE store_id=? ORDER BY name', s) for s in (1, 2)}, before)
        with closing(restaurant.get_db()) as conn, conn:   # as it was, for the other tests
            conn.execute("DELETE FROM staff_members WHERE store_id=3 AND name='New Person'")
            conn.execute("INSERT INTO staff_members (name, role, store_id, created_at) "
                         "VALUES ('Yong Tran', 'FOH - BOH', 3, '2026-06-23 00:00:00')")


class EveryShopToday(unittest.TestCase):
    """A Super in the all-shops view sees which shop has filled in which temperature record."""
    DAY = date(2026, 10, 12)

    @classmethod
    def setUpClass(cls):
        day = cls.DAY.isoformat()
        def fill(shop, types, **temps):
            client = signed_in('acct:today-' + shop, access={shop: 'admin'})
            for t in types:
                answer = client.post(f'/temperature/{t}/save', data={'date': day, 'recorded_by': 'Test', **temps.get(t, {})})
                assert answer.status_code == 302, (shop, t)
        # 45 °C is out of the safe range for every kind of food: cold, room or hot
        fill('mirrabooka', ['banh_mi', 'chef', 'pastry'], chef={'c1_temp_0': '45'})
        fill('morley', ['chef'])

    def setUp(self):
        real = restaurant.perth_today
        restaurant.perth_today = lambda: self.DAY
        self.addCleanup(setattr, restaurant, 'perth_today', real)

    def table(self, client):
        page = client.get('/').get_data(as_text=True)
        found = re.search(r'id="shops-today".*?</table>', page, re.S)
        if not found:
            return None
        table = {}
        for row in re.findall(r'<tr>(.*?)</tr>', found[0], re.S)[1:]:
            cells = [re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', c)).strip() for c in re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)]
            table[cells[0]] = cells[1:]
        return table

    def test_the_table(self):
        names = {s['id']: s['name'] for s in restaurant.get_stores()}
        units = {r['store_id']: r['c'] for r in rows(
            'SELECT store_id, COUNT(*) AS c FROM equipment_units WHERE active=1 GROUP BY 1')}
        self.assertTrue(all(units.get(s) for s in (1, 2, 3)), units)
        self.assertEqual([t['short'] for t in restaurant.TEMPERATURES.values()], ['Banh Mi', 'Chef', 'Pastry', 'Noodle Bar'])
        self.assertEqual(self.table(a_super()), {
            f'{names[1]} 3/3': ['Done', 'Done 1 out of zone', 'Done', '—', f'0/{units[1]} units'],
            f'{names[2]} 1/4': ['Missing', 'Done', 'Missing', 'Missing', f'0/{units[2]} units'],
            f'{names[3]} 0/3': ['Missing', 'Missing', 'Missing', '—', f'0/{units[3]} units'],
        })
        chef, = rows("SELECT id FROM temp_sessions WHERE store_id=1 AND type='chef' AND date=?", self.DAY.isoformat())
        self.assertIn(f'/temperature/view/{chef["id"]}', a_super().get('/').get_data(as_text=True))

    def test_only_in_the_all_shops_view(self):
        client = a_super()
        client.get('/super/set-store?store=2')
        self.assertIsNone(self.table(client))
        self.assertIsNone(self.table(signed_in('acct:today-admin', access={'morley': 'admin'})))

    def test_history_names_the_shop(self):
        def shop_column(client):
            page = client.get(f'/history?date_from={self.DAY}&date_to={self.DAY}').get_data(as_text=True)
            return page.count('<th>Shop</th>'), sorted(set(re.findall(r'<td class="small text-nowrap">([^<]*)</td>', page)))
        names = {s['id']: s['name'] for s in restaurant.get_stores()}
        self.assertEqual(shop_column(a_super()), (2, [names[1], names[2]]))
        self.assertEqual(shop_column(signed_in('acct:today-admin', access={'morley': 'admin'})), (0, []))
        client = a_super()
        client.get('/super/set-store?store=1')
        self.assertEqual(shop_column(client), (0, []))


class StyleSheet(unittest.TestCase):
    """Phones keep /static/ files until the address changes: the style sheet's address follows its content."""
    def test_the_address_changes_with_the_content(self):
        with open(os.path.join(WEBAPP, 'static', 'style.css'), 'rb') as f:
            content = f.read()
        version = hashlib.sha256(content).hexdigest()[:10]
        for page in (browser().get('/login'), a_super().get('/'), a_super().get('/history')):
            self.assertIn(f'/static/style.css?v={version}"', page.get_data(as_text=True))
        answer = browser().get(f'/static/style.css?v={version}')
        self.assertEqual(answer.data, content)
        self.assertIn(b'color: #6A1B9A', answer.data.split(b'.topbar-store-select {')[1][:200])
        answer.close()


class OtherPlaces(unittest.TestCase):
    """A laptop and PythonAnywhere: nothing is set there, so everything works as before."""
    def run_app(self, code, **settings):
        with tempfile.TemporaryDirectory() as folder:
            env = {k: v for k, v in os.environ.items() if not k.startswith(('MCQ_', 'IMAGEKIT_', 'RENDER'))}
            done = subprocess.run([sys.executable, '-c', 'import app, access; c = app.app.test_client(); s = app.get_stores()[0]\n' + code],
                                  cwd=WEBAPP, env={**env, 'MCQ_RESTAURANT_DATA': folder, **settings}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        return done.stdout.splitlines()[-1]

    SIGN_IN = ("r = c.post('/login', data={'mode': 'admin', 'branch': s['code'], 'password': s['admin_password'] or app.ADMIN_PASSWORD})\n"
               "print(r.status_code, r.location, c.get('/manager').status_code, c.get('/logout').location,"
               " c.post('/sso').status_code, c.get('/choose-shop').status_code, b'Operation Management' in c.get('/login').data,"
               " b'Face ID' in c.get('/login').data)")

    def test_shop_passwords_work_there(self):
        self.assertEqual(self.run_app(self.SIGN_IN), '302 / 200 /login 404 404 False True')

    def test_on_render_they_are_off_even_if_the_secret_was_forgotten(self):
        self.assertEqual(self.run_app(self.SIGN_IN, RENDER='true', MCQ_MASTER_URL='https://master.example'),
                         '200 None 302 https://master.example/#signout 303 302 True False')

    def test_session_key(self):
        self.assertNotIn('secure-key', restaurant.app.secret_key)
        path = os.path.join(FOLDER.name, 'session_key')
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path) as f:
            self.assertEqual(f.read(), restaurant.app.secret_key)


if __name__ == '__main__':
    unittest.main()
