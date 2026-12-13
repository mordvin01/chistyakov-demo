"""Запросы приложения: /api/<route>. Ответ — JSON, ошибка — {"error": "..."}."""
import hashlib
import hmac
import logging
import re
import secrets
import time

from .core import (ApiError, PAYMENTS, SERVICES, check, find_slots, index_busy, iso_day, is_day, is_int,
                   available, movable, quote, validate_config)
from .settings import normalize_phone

log = logging.getLogger('chistyakov')

CODE_TTL = 10 * 60 * 1000
CODE_ATTEMPTS = 5
CLIENT_SESSION = 180 * 86400 * 1000
ADMIN_SESSION = 30 * 86400 * 1000
MONTHS = ['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября',
          'ноября', 'декабря']


def money(n):
    return '{:,}'.format(int(round(n))).replace(',', ' ') + ' ₽'


def when(day, start):
    return '%d %s, %02d:%02d' % (int(day[8:]), MONTHS[int(day[5:7]) - 1], start // 60, start % 60)


def pretty_phone(p):
    d = p[2:]
    return '+7 %s %s-%s-%s' % (d[:3], d[3:6], d[6:8], d[8:])


def text(value, low, high, message):
    check(isinstance(value, str) and low <= len(value.strip()) <= high, message)
    return value.strip()


class Context:
    def __init__(self, ip='', token=''):
        self.ip, self.token = ip, token


class Api:
    def __init__(self, settings, store, sender, notify, clock=None):
        self.settings, self.store, self.sender, self.notify = settings, store, sender, notify
        self.real_ms = clock or (lambda: int(time.time() * 1000))

    def moscow(self):
        return self.real_ms() + 10800000

    def digest(self, *parts):
        return hmac.new(self.settings.secret, '|'.join(parts).encode(), hashlib.sha256).hexdigest()

    # Ответ: (данные, действие с cookie) — None, ('set', токен, секунд) или ('clear',)
    def handle(self, route, body, ctx):
        method = getattr(self, 'r_' + route.replace('/', '_'), None)
        check(method is not None, 'Нет такого запроса', 404)
        ctx.session = self.session(ctx)
        if route.startswith('manager/') and route != 'manager/logout':
            check(ctx.session is not None and ctx.session['admin'], 'Войдите по номеру админа', 401)
        result = method(body, ctx)
        return result if isinstance(result, tuple) else (result, None)

    def session(self, ctx):
        if not ctx.token or len(ctx.token) > 100:
            return None
        with self.store.lock:
            row = self.store.session(self.digest('session', ctx.token), self.real_ms())
        if row is None:
            return None
        admin = bool(row['admin']) and row['phone'] in self.settings.admin_phones
        return {'phone': row['phone'], 'admin': admin}

    def user(self, ctx):
        check(ctx.session is not None, 'Войдите по номеру телефона', 401)
        return ctx.session['phone']

    def public_config(self, cfg):
        keys = ('city', 'phone', 'rates', 'minimum', 'surcharge', 'extra', 'weekly', 'fortnight', 'buffer', 'version')
        return {k: cfg[k] for k in keys}

    def calc(self, b, cfg, phone):
        promo, pc = b.get('promo') or '', 0
        if promo:
            check(isinstance(promo, str) and len(promo) <= 30, 'Промокод не действует')
            promo = promo.strip().upper()
            found = next((p for p in cfg['promos'] if p['active'] and p['code'] == promo), None)
            check(found, 'Промокод не действует')
            check(not phone or not self.store.promo_used(phone, promo), 'Вы уже использовали этот промокод')
            pc = found['discount']
            check(pc > quote(b, cfg)['discount'], 'Скидка подписки уже больше или равна скидке по коду')
        return quote(b, cfg, pc), promo

    # Клиент
    def r_init(self, b, ctx):
        with self.store.lock:
            cfg = self.store.config()
            user = self.store.person(ctx.session['phone']) if ctx.session else None
        return {'user': user, 'cfg': self.public_config(cfg), 'demo': self.sender.shows_code, 'accepting': True,
                'company': self.settings.company, 'policy': self.settings.policy_url,
                'consent': self.settings.consent_url}

    def r_code(self, b, ctx):
        phone = normalize_phone(b.get('phone'))
        check(phone, 'Введите номер мобильного: +7 9XX XXX-XX-XX')
        if phone not in self.settings.admin_phones:
            check(b.get('agree') is True, 'Подтвердите согласие на обработку данных')
        now = self.real_ms()
        code = '%06d' % (100000 + secrets.randbelow(900000))
        with self.store.tx() as s:
            n, last = s.sends(now - 3600000, phone=phone)
            if last and now - last < 60000:
                raise ApiError(429, 'Код уже отправлен. Новый можно запросить через %d сек.' % ((60000 - now + last) // 1000 + 1))
            check(n < 5, 'Слишком много запросов кода. Попробуйте через час', 429)
            check(s.sends(now - 3600000, ip=ctx.ip)[0] < 10, 'Слишком много запросов кода. Попробуйте позже', 429)
            check(s.sends(now - 86400000)[0] < self.settings.sms_daily_limit,
                  'Вход временно недоступен. Позвоните нам, и мы примем заказ по телефону', 429)
            s.put_code(phone, self.digest('code', phone, code), now + CODE_TTL)
            s.log_send(phone, ctx.ip, now)
        try:
            self.sender.send(phone, 'Код для входа в ЧИСТЯКОВ: %s. Никому его не сообщайте.' % code)
        except Exception as e:
            log.error('Код не отправлен: %s', e)
            with self.store.tx() as s:
                s.drop_code(phone)
            raise ApiError(502, 'Не удалось отправить СМС. Попробуйте ещё раз через минуту')
        return {'ok': True, 'demoCode': code} if self.sender.shows_code else {'ok': True}

    def r_verify(self, b, ctx):
        phone = normalize_phone(b.get('phone'))
        code = b.get('code')
        check(phone and isinstance(code, str) and re.fullmatch(r'\d{6}', code), 'Введите 6 цифр из СМС')
        now, wrong = self.real_ms(), False
        admin = phone in self.settings.admin_phones
        token = secrets.token_urlsafe(32)
        with self.store.tx() as s:
            row = s.code(phone)
            check(row is not None and row['expires'] > now, 'Код устарел. Запросите новый')
            check(row['attempts'] < CODE_ATTEMPTS, 'Слишком много попыток. Запросите новый код', 429)
            if not hmac.compare_digest(row['hash'], self.digest('code', phone, code)):
                s.code_attempt(phone)
                wrong = True
            else:
                s.drop_code(phone)
                s.ensure_person(phone, now)
                if ctx.token:
                    s.drop_session(self.digest('session', ctx.token))
                ttl = ADMIN_SESSION if admin else CLIENT_SESSION
                s.add_session(self.digest('session', token), phone, admin, now, now + ttl)
                if admin:
                    s.audit(now, phone, 'admin-login', {'ip': ctx.ip})
        check(not wrong, 'Неверный код')
        return {'ok': True, 'admin': admin}, ('set', token, (ADMIN_SESSION if admin else CLIENT_SESSION) // 1000)

    def r_logout(self, b, ctx):
        if ctx.token:
            with self.store.tx() as s:
                s.drop_session(self.digest('session', ctx.token))
        return {'ok': True}, ('clear',)

    def r_remove(self, b, ctx):
        phone, now = self.user(ctx), self.real_ms()
        with self.store.tx() as s:
            active = [v for v in s.visits('phone = ?', (phone,)) if v['state'] in ('booked', 'progress')]
            check(not active, 'Сначала отмените активные визиты')
            s.anonymize_visits(phone, 'deleted-' + secrets.token_hex(6))
            s.delete_person(phone)
            s.audit(now, phone[:5] + '…', 'account-removed', {})
        return {'ok': True}, ('clear',)

    def r_address(self, b, ctx):
        phone = self.user(ctx)
        address = text(b.get('address'), 5, 300, 'Введите адрес полностью')
        with self.store.tx() as s:
            person = s.person(phone)
            addresses = [a for a in person['addresses'] if a != address]
            if not b.get('remove'):
                addresses.insert(0, address)
            s.save_person(phone, person['name'], addresses[:15])
        return {'ok': True}

    def r_estimate(self, b, ctx):
        phone = ctx.session['phone'] if ctx.session else ''
        now = self.moscow()
        with self.store.lock:
            cfg = self.store.config()
            q, _ = self.calc(b, cfg, phone)
            days = find_slots(cfg, index_busy(self.store.busy_from(iso_day(now))), q, int(b['interval']), now) \
                if b.get('slots') else []
        return {'q': q, 'days': days, 'version': cfg['version']}

    def r_book(self, b, ctx):
        phone, now, real = self.user(ctx), self.moscow(), self.real_ms()
        name = text(b.get('name'), 2, 80, 'Заполните имя и полный адрес')
        address = text(b.get('address'), 5, 300, 'Заполните имя и полный адрес')
        note = text(b.get('note') or '', 0, 500, 'Комментарий — не длиннее 500 знаков')
        check(b.get('payment') in PAYMENTS, 'Выберите способ оплаты')
        check(is_day(b.get('day')) and is_int(b.get('start')) and 0 <= b['start'] < 1440 and b['start'] % 30 == 0,
              'Выберите время заново')
        ref = b.get('ref')
        check(isinstance(ref, str) and 1 <= len(ref) <= 64, 'Обновите страницу и повторите')
        day, start = b['day'], int(b['start'])
        with self.store.tx() as s:
            bid = s.order_by_ref(phone, ref)
            if bid is not None:  # повторное нажатие или повтор после обрыва связи
                return {'ok': True, 'id': bid}
            cfg = s.config()
            check(b.get('version') == cfg['version'], 'Тарифы обновились. Проверьте сумму', 409)
            q, promo = self.calc(b, cfg, phone)
            plans = available(cfg, index_busy(s.busy_from(iso_day(now))), day, start, q, int(b['interval']), now)
            check(plans and q['cost'] == b.get('cost'), 'Выберите время заново')
            body = {'kind': b['kind'], 'service': b['service'], 'area': int(b['area']), 'interval': int(b['interval']),
                    'add': {k: int(v) for k, v in b['add'].items()}, 'name': name, 'address': address,
                    'note': note, 'payment': b['payment'], 'q': q, 'cost': q['cost'], 'version': cfg['version'],
                    'ref': ref, 'city': cfg['city']}
            bid = s.add_order(phone, ref, real)
            for plan in plans:
                s.add_visit(bid, phone, plan, promo, body, real)
            person = s.person(phone)
            addresses = person['addresses']
            if b.get('saveAddress') and address not in addresses:
                addresses = [address] + addresses
            s.save_person(phone, name, addresses[:15])
            s.audit(real, phone, 'book', {'bid': bid, 'visits': len(plans)})
        self.notify('Новый заказ №%d\n%s, %s\n%s · %d м²\n%s · %s%s\n%s\n%s' % (
            bid, name, pretty_phone(phone), SERVICES[body['service']]['name'], body['area'],
            when(plans[0]['day'], start), money(q['cost']),
            ' за визит, всего визитов: %d' % len(plans) if len(plans) > 1 else '',
            address, note or ''))
        return {'ok': True, 'id': bid}

    def r_visits(self, b, ctx):
        phone = self.user(ctx)
        with self.store.lock:
            return self.store.visits('phone = ?', (phone,))

    def own_visit(self, s, b, phone):
        vid = b.get('id')
        v = s.visit(int(vid)) if is_int(vid) else None
        check(v is not None and v['phone'] == phone, 'Визит не найден', 404)
        return v

    def r_moveslots(self, b, ctx):
        phone, now = self.user(ctx), self.moscow()
        with self.store.lock:
            v = self.own_visit(self.store, b, phone)
            check(movable(v, now), 'Перенести можно не позже чем за 24 часа до начала')
            cfg = self.store.config()
            days = find_slots(cfg, index_busy(self.store.busy_from(iso_day(now), v['id'])), v['q'], 0, now)
        days = [{'date': d['date'], 'times': [t for t in d['times'] if d['date'] != v['day'] or t != v['start']]}
                for d in days]
        return {'days': [d for d in days if d['times']]}

    def r_move(self, b, ctx):
        phone, now, real = self.user(ctx), self.moscow(), self.real_ms()
        check(is_day(b.get('day')) and is_int(b.get('start')), 'Выберите время')
        with self.store.tx() as s:
            v = self.own_visit(s, b, phone)
            check(movable(v, now), 'Перенести можно не позже чем за 24 часа до начала')
            plans = available(s.config(), index_busy(s.busy_from(iso_day(now), v['id'])), b['day'], int(b['start']),
                              v['q'], 0, now)
            check(plans, 'Это время уже заняли. Выберите другое')
            p = plans[0]
            s.update_visit(v['id'], real, day=p['day'], start=p['start'], end=p['end'], team=p['team'])
            s.audit(real, phone, 'move', {'id': v['id'], 'from': [v['day'], v['start']], 'to': [p['day'], p['start']]})
        self.notify('Перенос визита №%d\n%s, %s\nбыло: %s\nстало: %s' % (
            v['id'], v['name'], pretty_phone(phone), when(v['day'], v['start']), when(p['day'], p['start'])))
        return {'ok': True, 'day': p['day'], 'start': p['start']}

    def r_visit(self, b, ctx):
        phone, real = self.user(ctx), self.real_ms()
        action = b.get('action')
        with self.store.tx() as s:
            v = self.own_visit(s, b, phone)
            if action == 'cancel':
                check(v['state'] == 'booked', 'Этот визит уже нельзя отменить')
                ids = [v['id']]
                if b.get('all'):
                    ids += [r['id'] for r in s.visits('bid = ?', (v['bid'],))
                            if r['id'] != v['id'] and r['day'] >= v['day'] and r['state'] == 'booked']
                for i in ids:
                    s.update_visit(i, real, state='cancelled')
                s.audit(real, phone, 'cancel', {'ids': ids})
            elif action == 'rate':
                check(v['state'] == 'done', 'Оценить можно после уборки')
                check(is_int(b.get('rating')) and 1 <= b['rating'] <= 5, 'Поставьте оценку от 1 до 5')
                s.update_visit(v['id'], real, rating=int(b['rating']))
            else:
                raise ApiError(400, 'Неизвестное действие')
        if action == 'cancel':
            self.notify('Отмена: %s\n%s, %s\n%s' % (
                'все визиты подписки' if len(ids) > 1 else 'визит №%d' % v['id'], v['name'], pretty_phone(phone),
                when(v['day'], v['start'])))
        return {'ok': True}

    # Админ
    def r_manager_data(self, b, ctx):
        with self.store.lock:
            return {'cfg': self.store.config(), 'visits': self.store.visits(), 'demo': False, 'live': False,
                    'me': pretty_phone(ctx.session['phone'])}

    def r_manager_visit(self, b, ctx):
        action, real = b.get('action'), self.real_ms()
        allowed = {'progress': ('booked',), 'done': ('booked', 'progress'), 'cancel': ('booked', 'progress'),
                   'paid': ('booked', 'progress', 'done')}
        check(action in allowed, 'Неизвестное действие')
        with self.store.tx() as s:
            vid = b.get('id')
            v = s.visit(int(vid)) if is_int(vid) else None
            check(v is not None, 'Визит не найден', 404)
            check(v['state'] in allowed[action], 'Статус уже изменился. Обновите список', 409)
            if action == 'paid':
                s.update_visit(v['id'], real, paid=0 if v['paid'] else 1)
            else:
                s.update_visit(v['id'], real, state='cancelled' if action == 'cancel' else action)
            s.audit(real, ctx.session['phone'], 'visit-' + action, {'id': v['id']})
        return {'ok': True}

    def r_manager_config(self, b, ctx):
        real = self.real_ms()
        with self.store.tx() as s:
            current = s.config()
            check(b.get('version') == current['version'],
                  'Настройки уже поменяли в другом окне. Обновите страницу и внесите правки заново', 409)
            cfg = validate_config(b, current['version'] + 1)
            s.save_config(cfg)
            s.audit(real, ctx.session['phone'], 'config', {'version': cfg['version']})
        return cfg

    def r_manager_logout(self, b, ctx):
        return self.r_logout(b, ctx)
