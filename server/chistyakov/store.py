"""Хранение данных в SQLite.

Все запросы к базе идут через одну блокировку: две записи на одно время
не пройдут одновременно, а нагрузка у службы уборки небольшая.
"""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager

from .core import default_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS people (
  phone TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', addresses TEXT NOT NULL DEFAULT '[]',
  created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
  bid INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL, ref TEXT NOT NULL, created INTEGER NOT NULL,
  UNIQUE (phone, ref));
CREATE TABLE IF NOT EXISTS visits (
  id INTEGER PRIMARY KEY AUTOINCREMENT, bid INTEGER NOT NULL REFERENCES orders(bid), phone TEXT NOT NULL,
  day TEXT NOT NULL, start INTEGER NOT NULL, "end" INTEGER NOT NULL, team TEXT NOT NULL,
  state TEXT NOT NULL, paid INTEGER NOT NULL DEFAULT 0, rating INTEGER, promo TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS visits_day ON visits (day);
CREATE INDEX IF NOT EXISTS visits_phone ON visits (phone);
CREATE INDEX IF NOT EXISTS visits_bid ON visits (bid);
CREATE TABLE IF NOT EXISTS sessions (
  token TEXT PRIMARY KEY, phone TEXT NOT NULL, admin INTEGER NOT NULL, created INTEGER NOT NULL,
  expires INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS sessions_phone ON sessions (phone);
CREATE TABLE IF NOT EXISTS codes (
  phone TEXT PRIMARY KEY, hash TEXT NOT NULL, expires INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS sends (phone TEXT NOT NULL, ip TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS sends_at ON sends (at);
CREATE TABLE IF NOT EXISTS audit (at INTEGER NOT NULL, who TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL);
"""

VISIT_COLUMNS = ('id', 'bid', 'phone', 'day', 'start', 'end', 'team', 'state', 'paid', 'rating', 'promo', 'body')


def visit_from_row(row):
    v = json.loads(row['body'])
    v.update(id=row['id'], bid=row['bid'], phone=row['phone'], day=row['day'], start=row['start'],
             end=row['end'], team=json.loads(row['team']), state=row['state'], paid=bool(row['paid']),
             promo=row['promo'])
    if row['rating'] is not None:
        v['rating'] = row['rating']
    return v


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        for pragma in ('journal_mode=WAL', 'synchronous=FULL', 'foreign_keys=ON', 'busy_timeout=5000'):
            self.db.execute('PRAGMA ' + pragma)
        with self.lock:
            self.db.executescript(SCHEMA)
            if self._meta('config') is None:
                self.db.execute('INSERT INTO meta VALUES (?, ?)', ('config', json.dumps(default_config())))
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    @contextmanager
    def tx(self):
        """Одна транзакция под общей блокировкой: всё или ничего."""
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self
            except BaseException:
                self.db.execute('ROLLBACK')
                raise
            self.db.execute('COMMIT')

    def q(self, sql, args=()):
        return self.db.execute(sql, args)

    def _meta(self, key):
        row = self.q('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
        return None if row is None else row['value']

    # Настройки
    def config(self):
        return json.loads(self._meta('config'))

    def save_config(self, cfg):
        self.q('UPDATE meta SET value = ? WHERE key = ?', (json.dumps(cfg, ensure_ascii=False), 'config'))

    # Клиенты
    def person(self, phone):
        row = self.q('SELECT * FROM people WHERE phone = ?', (phone,)).fetchone()
        if row is None:
            return None
        return {'phone': row['phone'], 'name': row['name'], 'addresses': json.loads(row['addresses'])}

    def ensure_person(self, phone, now):
        self.q('INSERT OR IGNORE INTO people (phone, created) VALUES (?, ?)', (phone, now))

    def save_person(self, phone, name, addresses):
        self.q('UPDATE people SET name = ?, addresses = ? WHERE phone = ?',
               (name, json.dumps(addresses, ensure_ascii=False), phone))

    def delete_person(self, phone):
        self.q('DELETE FROM people WHERE phone = ?', (phone,))
        self.q('DELETE FROM sessions WHERE phone = ?', (phone,))
        self.q('DELETE FROM codes WHERE phone = ?', (phone,))

    # Заказы и визиты
    def order_by_ref(self, phone, ref):
        row = self.q('SELECT bid FROM orders WHERE phone = ? AND ref = ?', (phone, ref)).fetchone()
        return None if row is None else row['bid']

    def add_order(self, phone, ref, now):
        return self.q('INSERT INTO orders (phone, ref, created) VALUES (?, ?, ?)', (phone, ref, now)).lastrowid

    def add_visit(self, bid, phone, plan, promo, body, now):
        return self.q('INSERT INTO visits (bid, phone, day, start, "end", team, state, promo, body, created, updated) '
                      'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                      (bid, phone, plan['day'], plan['start'], plan['end'], json.dumps(plan['team']), 'booked',
                       promo, json.dumps(body, ensure_ascii=False), now, now)).lastrowid

    def visit(self, vid):
        row = self.q('SELECT * FROM visits WHERE id = ?', (vid,)).fetchone()
        return None if row is None else visit_from_row(row)

    def visits(self, where='1', args=()):
        rows = self.q('SELECT * FROM visits WHERE %s ORDER BY day DESC, start DESC, id DESC' % where, args)
        return [visit_from_row(r) for r in rows]

    def busy_from(self, day, exclude=None):
        rows = self.q('SELECT id, day, start, "end", team FROM visits WHERE state != ? AND day >= ? AND id != ?',
                      ('cancelled', day, exclude or 0))
        return [{'id': r['id'], 'day': r['day'], 'start': r['start'], 'end': r['end'], 'team': json.loads(r['team'])}
                for r in rows]

    def promo_used(self, phone, promo):
        return self.q('SELECT 1 FROM visits WHERE phone = ? AND promo = ? AND state != ? LIMIT 1',
                      (phone, promo, 'cancelled')).fetchone() is not None

    def update_visit(self, vid, now, **fields):
        cols, args = [], []
        for key, value in fields.items():
            cols.append('"%s" = ?' % key)
            args.append(json.dumps(value) if key == 'team' else value)
        self.q('UPDATE visits SET %s, updated = ? WHERE id = ?' % ', '.join(cols), (*args, now, vid))

    def anonymize_visits(self, phone, alias):
        for row in self.q('SELECT id, body FROM visits WHERE phone = ?', (phone,)).fetchall():
            body = json.loads(row['body'])
            body.update(name='Удалённый клиент', address='', note='')
            self.q('UPDATE visits SET phone = ?, body = ? WHERE id = ?',
                   (alias, json.dumps(body, ensure_ascii=False), row['id']))
        self.q('UPDATE orders SET phone = ? WHERE phone = ?', (alias, phone))

    # Вход
    def put_code(self, phone, digest, expires):
        self.q('INSERT OR REPLACE INTO codes (phone, hash, expires, attempts) VALUES (?, ?, ?, 0)',
               (phone, digest, expires))

    def code(self, phone):
        return self.q('SELECT * FROM codes WHERE phone = ?', (phone,)).fetchone()

    def code_attempt(self, phone):
        self.q('UPDATE codes SET attempts = attempts + 1 WHERE phone = ?', (phone,))

    def drop_code(self, phone):
        self.q('DELETE FROM codes WHERE phone = ?', (phone,))

    def log_send(self, phone, ip, now):
        self.q('INSERT INTO sends VALUES (?, ?, ?)', (phone, ip, now))

    def sends(self, since, phone=None, ip=None):
        sql, args = 'SELECT COUNT(*) AS n, MAX(at) AS last FROM sends WHERE at >= ?', [since]
        if phone is not None:
            sql += ' AND phone = ?'
            args.append(phone)
        if ip is not None:
            sql += ' AND ip = ?'
            args.append(ip)
        row = self.q(sql, args).fetchone()
        return row['n'], row['last']

    def add_session(self, digest, phone, admin, now, expires):
        self.q('INSERT INTO sessions VALUES (?, ?, ?, ?, ?)', (digest, phone, int(admin), now, expires))

    def session(self, digest, now):
        return self.q('SELECT * FROM sessions WHERE token = ? AND expires > ?', (digest, now)).fetchone()

    def drop_session(self, digest):
        self.q('DELETE FROM sessions WHERE token = ?', (digest,))

    # Журнал действий: кто и что поменял
    def audit(self, now, who, action, details):
        self.q('INSERT INTO audit VALUES (?, ?, ?, ?)', (now, who, action, json.dumps(details, ensure_ascii=False)))

    # Обслуживание
    def cleanup(self, now):
        with self.tx():
            self.q('DELETE FROM sessions WHERE expires <= ?', (now,))
            self.q('DELETE FROM codes WHERE expires <= ?', (now,))
            self.q('DELETE FROM sends WHERE at < ?', (now - 2 * 86400000,))

    def backup(self, target):
        with self.lock:
            dest = sqlite3.connect(target)
            try:
                self.db.backup(dest)
            finally:
                dest.close()
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
