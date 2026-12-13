"""Проверка сервера целиком: настоящие HTTP-запросы к запущенному серверу."""
import http.client
import itertools
import json
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from chistyakov import settings as settings_module
from chistyakov.core import iso_day, moscow_ms, next_day
from chistyakov.web import build

ADMIN = '+79990000001'
ips = itertools.count(1)
phones = itertools.count(1)


def new_phone():
    return '+7912%07d' % next(phones)


class Client:
    def __init__(self, port):
        self.port, self.cookie, self.ip = port, '', '10.0.%d.%d' % divmod(next(ips), 250)

    def raw(self, method, path, body=b'', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=20)
        h = {'X-Forwarded-For': self.ip}
        if self.cookie:
            h['Cookie'] = self.cookie
        h.update(headers or {})
        conn.request(method, path, body, h)
        resp = conn.getresponse()
        data = resp.read()
        cookie = resp.getheader('Set-Cookie')
        if cookie:
            value = cookie.split(';')[0]
            self.cookie = '' if value == 'sid=' else value
        conn.close()
        return resp, data

    def call(self, route, body=None, headers=None):
        h = {'Content-Type': 'application/json'}
        h.update(headers or {})
        resp, data = self.raw('POST', '/api/' + route, json.dumps(body or {}).encode(), h)
        return resp.status, json.loads(data)

    def ok(self, route, body=None):
        status, data = self.call(route, body)
        assert status == 200, (route, status, data)
        return data

    def login(self, phone=None, agree=True):
        phone = phone or new_phone()
        code = self.ok('code', {'phone': phone, 'agree': agree})['demoCode']
        return phone, self.ok('verify', {'phone': phone, 'code': code})


ORDER = {'kind': 'flat', 'service': 'regular', 'area': 40, 'interval': 0, 'add': {}, 'promo': ''}


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        settings = settings_module.load(env_file=Path(cls.tmp) / 'none.env', overrides={
            'MODE': 'dev', 'PORT': '0', 'DATA_DIR': cls.tmp, 'ADMIN_PHONES': ADMIN, 'SMS_PROVIDER': 'console',
            'TRUST_PROXY': '1', 'PUBLIC_ORIGIN': '', 'TELEGRAM_BOT_TOKEN': '', 'TELEGRAM_CHAT_ID': ''})
        cls.server, cls.store = build(settings)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def client(self):
        return Client(self.port)

    def book(self, c, order=None, min_day=0, ref=None):
        order = dict(order or ORDER)
        est = c.ok('estimate', dict(order, slots=True))
        days = [d for d in est['days'] if d['date'] >= next_day(iso_day(moscow_ms()), min_day)]
        day = days[0]
        body = dict(order, name='Тест Тестов', address='ул. Проверочная, 1', note='', payment='cash',
                    saveAddress=True, day=day['date'], start=day['times'][0], cost=est['q']['cost'],
                    version=est['version'], ref=ref or 'ref-%d' % next(ips))
        return c.ok('book', body), body

    # Вход
    def test_login(self):
        c = self.client()
        init = c.ok('init')
        self.assertIsNone(init['user'])
        self.assertTrue(init['demo'])
        self.assertNotIn('staff', init['cfg'])
        self.assertNotIn('promos', init['cfg'])
        phone = new_phone()
        self.assertEqual(c.call('code', {'phone': phone})[0], 400)  # без согласия
        self.assertEqual(c.call('code', {'phone': '12345', 'agree': True})[0], 400)
        code = c.ok('code', {'phone': phone, 'agree': True})['demoCode']
        wrong = '000000' if code != '000000' else '111111'
        self.assertEqual(c.call('verify', {'phone': phone, 'code': wrong}), (400, {'error': 'Неверный код'}))
        self.assertEqual(c.ok('verify', {'phone': '8' + phone[2:], 'code': code}), {'ok': True, 'admin': False})
        self.assertEqual(c.ok('init')['user']['phone'], phone)
        self.assertEqual(c.call('verify', {'phone': phone, 'code': code})[0], 400)  # код одноразовый
        c.ok('logout')
        self.assertIsNone(c.ok('init')['user'])
        self.assertEqual(c.call('visits')[0], 401)

    def test_code_limits(self):
        c, phone = self.client(), new_phone()
        code = c.ok('code', {'phone': phone, 'agree': True})['demoCode']
        self.assertEqual(c.call('code', {'phone': phone, 'agree': True})[0], 429)
        for _ in range(5):
            self.assertEqual(c.call('verify', {'phone': phone, 'code': '000001' if code != '000001' else '000002'})[0], 400)
        self.assertEqual(c.call('verify', {'phone': phone, 'code': code})[0], 429)  # попытки кончились
        many = self.client()
        statuses = [many.call('code', {'phone': new_phone(), 'agree': True})[0] for _ in range(11)]
        self.assertEqual(statuses[-1], 429)  # не больше 10 кодов в час с одного адреса

    # Заказы
    def test_booking(self):
        c = self.client()
        phone, _ = c.login()
        result, body = self.book(c)
        again = c.ok('book', body)  # повторное нажатие не создаёт второй заказ
        self.assertEqual(again['id'], result['id'])
        visits = c.ok('visits')
        self.assertEqual(len(visits), 1)
        v = visits[0]
        self.assertEqual((v['state'], v['phone'], v['day'], v['start']), ('booked', phone, body['day'], body['start']))
        self.assertEqual(len(v['team']), v['q']['crew'])
        profile = c.ok('init')['user']
        self.assertEqual((profile['name'], profile['addresses']), ('Тест Тестов', ['ул. Проверочная, 1']))
        self.assertEqual(c.call('book', dict(body, ref='other', cost=body['cost'] + 1)),
                         (400, {'error': 'Выберите время заново'}))
        self.assertEqual(c.call('book', dict(body, ref='other2', version=body['version'] - 1))[0], 409)
        self.assertEqual(self.client().call('book', dict(body, ref='x'))[0], 401)

    def test_no_double_booking(self):
        """Одно и то же время продаётся, пока хватает клинеров, потом — отказ."""
        c = self.client()
        c.login()
        order = dict(ORDER, area=300)  # много работы: нужна большая бригада
        _, body = self.book(c, order)
        statuses = []
        for i in range(12):
            statuses.append(c.call('book', dict(body, ref='same-slot-%d' % i))[0])
        self.assertIn(400, statuses)
        day_visits = [v for v in c.ok('visits') if v['day'] == body['day'] and v['start'] == body['start']]
        used = [p for v in day_visits for p in v['team']]
        self.assertEqual(len(used), len(set(used)), 'один клинер попал в два заказа на одно время')

    def test_subscription(self):
        c = self.client()
        c.login()
        result, _ = self.book(c, dict(ORDER, interval=7))
        visits = [v for v in c.ok('visits') if v['bid'] == result['id']]
        self.assertEqual(len(visits), 4)
        self.assertEqual(len({v['day'] for v in visits}), 4)
        first = min(visits, key=lambda v: v['day'])
        c.ok('visit', {'id': first['id'], 'action': 'cancel', 'all': True})
        self.assertEqual({v['state'] for v in c.ok('visits') if v['bid'] == result['id']}, {'cancelled'})

    def test_move(self):
        c = self.client()
        c.login()
        self.book(c, min_day=3)
        v = c.ok('visits')[0]
        days = c.ok('moveslots', {'id': v['id']})['days']
        self.assertFalse(any(d['date'] == v['day'] and v['start'] in d['times'] for d in days))
        target = next(d for d in days if d['date'] != v['day'] and d['date'] >= next_day(iso_day(moscow_ms()), 2))
        moved = c.ok('move', {'id': v['id'], 'day': target['date'], 'start': target['times'][0]})
        self.assertEqual((moved['day'], moved['start']), (target['date'], target['times'][0]))
        after = c.ok('visits')[0]
        self.assertEqual((after['day'], after['start'], after['id']), (target['date'], target['times'][0], v['id']))
        stranger = self.client()
        stranger.login()
        self.assertEqual(stranger.call('moveslots', {'id': v['id']})[0], 404)
        self.assertEqual(stranger.call('visit', {'id': v['id'], 'action': 'cancel'})[0], 404)

    def test_promo(self):
        c = self.client()
        c.login()
        est = c.ok('estimate', dict(ORDER, promo='start10'))
        self.assertEqual(est['q']['discount'], 10)
        self.assertEqual(c.call('estimate', dict(ORDER, promo='NOPE'))[1], {'error': 'Промокод не действует'})
        self.book(c, dict(ORDER, promo='START10'))
        self.assertEqual(c.call('estimate', dict(ORDER, promo='START10'))[1], {'error': 'Вы уже использовали этот промокод'})

    # Админ
    def test_admin(self):
        c = self.client()
        c.login()
        self.assertEqual(c.call('manager/data')[0], 401)
        client_visit = (self.book(c)[0], c.ok('visits')[0])[1]
        self.assertEqual(c.call('visit', {'id': client_visit['id'], 'action': 'rate', 'rating': 5})[0], 400)

        admin = self.client()
        _, verified = admin.login(ADMIN, agree=False)
        self.assertTrue(verified['admin'])
        data = admin.ok('manager/data')
        self.assertEqual(data['me'], '+7 999 000-00-01')
        self.assertFalse(data['demo'])
        self.assertIn('staff', data['cfg'])
        self.assertIn(client_visit['id'], [v['id'] for v in data['visits']])
        for action in ('progress', 'done', 'paid'):
            admin.ok('manager/visit', {'id': client_visit['id'], 'action': action})
        self.assertEqual(admin.call('manager/visit', {'id': client_visit['id'], 'action': 'progress'})[0], 409)
        c.ok('visit', {'id': client_visit['id'], 'action': 'rate', 'rating': 5})
        v = c.ok('visits')[0]
        self.assertEqual((v['state'], v['paid'], v['rating']), ('done', True, 5))

        cfg = data['cfg']
        cfg['rates']['regular'] = 65
        saved = admin.ok('manager/config', cfg)
        self.assertEqual((saved['version'], saved['rates']['regular']), (cfg['version'] + 1, 65))
        self.assertEqual(admin.call('manager/config', cfg)[0], 409)  # старая версия настроек
        self.assertEqual(c.ok('init')['cfg']['rates']['regular'], 65)
        self.assertEqual(admin.call('manager/live', {'on': True})[0], 404)
        admin.ok('manager/logout')
        self.assertEqual(admin.call('manager/data')[0], 401)

    def test_remove_account(self):
        c = self.client()
        phone, _ = c.login()
        self.book(c)
        self.assertEqual(c.call('remove', {'confirm': True})[0], 400)
        c.ok('visit', {'id': c.ok('visits')[0]['id'], 'action': 'cancel'})
        c.ok('remove', {'confirm': True})
        self.assertEqual(c.cookie, '')
        with self.store.lock:
            self.assertIsNone(self.store.person(phone))
            self.assertEqual(self.store.visits('phone = ?', (phone,)), [])
            names = {v['name'] for v in self.store.visits("phone LIKE 'deleted-%'")}
        self.assertEqual(names, {'Удалённый клиент'})

    # HTTP
    def test_http_guards(self):
        c = self.client()
        self.assertEqual(c.call('init', headers={'Origin': 'https://evil.example'})[0], 403)
        resp, _ = c.raw('POST', '/api/init', b'{}', {'Content-Type': 'text/plain'})
        self.assertEqual(resp.status, 415)
        resp, _ = c.raw('POST', '/api/init', b'{"a":"' + b'x' * 70000 + b'"}', {'Content-Type': 'application/json'})
        self.assertEqual(resp.status, 413)
        self.assertEqual(c.call('nothing')[0], 404)
        self.assertEqual(c.call('__init__')[0], 404)
        resp, page = c.raw('GET', '/')
        self.assertEqual(resp.status, 200)
        self.assertIn(b'<meta name="chistyakov-server" content="1">', page)
        self.assertIn("connect-src 'self'", resp.getheader('Content-Security-Policy'))
        self.assertEqual(c.raw('GET', '/', headers={'If-None-Match': resp.getheader('ETag')})[0].status, 304)
        for path in ('/server/chistyakov/api.py', '/../index.html', '/data/chistyakov.sqlite3', '/secret.key'):
            self.assertEqual(c.raw('GET', path)[0].status, 404, path)
        self.assertEqual(c.raw('GET', '/healthz')[1], b'ok')

    def test_backup(self):
        target = Path(self.tmp) / 'copy.sqlite3'
        self.store.backup(str(target))
        with sqlite3.connect(str(target)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM meta WHERE key = 'config'").fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
