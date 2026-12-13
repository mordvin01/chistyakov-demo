"""Расчёт стоимости и свободного времени.

Повторяет функции quote, available и findSlots из index.html: приложение
считает цену сразу на телефоне, а сервер пересчитывает её перед записью.
Меняете правила расчёта в одном месте — меняйте и во втором, а потом
запускайте tests/test_core.py: он сверяет результаты с образцами,
посчитанными самим приложением.
"""
import math
import time
from datetime import date, timedelta

KINDS = {'flat': 'Квартира', 'house': 'Дом', 'office': 'Коммерция'}
SERVICES = {
    'regular': {'name': 'Поддерживающая', 'speed': 24},
    'deep': {'name': 'Генеральная', 'speed': 12},
    'repair': {'name': 'После ремонта', 'speed': 8},
    'windows': {'name': 'Мытьё окон', 'speed': 5},
    'textile': {'name': 'Химчистка мебели', 'speed': 4},
}
# Ключ: (название, минут работы на единицу)
EXTRAS = {
    'oven': ('Духовка внутри', 30), 'fridge': ('Холодильник внутри', 30),
    'glass': ('Окно до 2 м²', 30), 'sofa': ('Двухместный диван', 60),
    'iron': ('Глажка, 1 час', 60), 'bath': ('Ещё один санузел', 30),
}
STATUSES = {'booked': 'Забронировано', 'progress': 'Идёт уборка', 'done': 'Выполнено', 'cancelled': 'Отменено'}
PAYMENTS = {'cash': 'Наличные', 'sbp': 'Перевод по СБП'}


def _staff(i, start, end, days):
    return {'id': i, 'name': 'Клинер %d' % i, 'active': True, 'start': start, 'end': end, 'days': days, 'off': []}


def default_config():
    return {
        'city': 'Пенза', 'phone': '',
        'rates': {'regular': 60, 'deep': 115, 'repair': 150, 'windows': 320, 'textile': 540},
        'minimum': {'regular': 1900, 'deep': 3400, 'repair': 4800, 'windows': 1500, 'textile': 1800},
        'surcharge': {'flat': 0, 'house': 10, 'office': 0},
        'extra': {'oven': 550, 'fridge': 600, 'glass': 450, 'sofa': 1800, 'iron': 650, 'bath': 500},
        'weekly': 15, 'fortnight': 10, 'buffer': 30,
        'staff': [
            _staff(1, 8, 18, [1, 2, 3, 4, 5]), _staff(2, 9, 20, [2, 3, 4, 5, 6]),
            _staff(3, 9, 19, [0, 1, 4, 5, 6]), _staff(4, 8, 20, [1, 2, 3, 4, 5, 6]),
            _staff(5, 9, 18, [1, 2, 3, 4, 5, 6]), _staff(6, 9, 21, [0, 2, 3, 4, 5, 6]),
            _staff(7, 8, 17, [1, 2, 3, 4, 5]), _staff(8, 9, 20, [0, 3, 4, 5, 6]),
            _staff(9, 8, 18, [1, 2, 3, 4, 5]), _staff(10, 9, 19, [1, 2, 4, 5, 6]),
            _staff(11, 8, 20, [0, 1, 2, 3, 4, 6]), _staff(12, 9, 18, [2, 3, 4, 5, 6]),
        ],
        'promos': [{'code': 'START10', 'discount': 10, 'active': True}],
        'version': 1,
    }


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def check(ok, message, status=400):
    if not ok:
        raise ApiError(status, message)


DAY_MS = 86400000
EPOCH = date(1970, 1, 1)


def moscow_ms():
    """Московское время в миллисекундах, записанное как UTC (как moscow() в приложении)."""
    return int(time.time() * 1000) + 10800000


def is_day(value):
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def day_ms(day):
    return (date.fromisoformat(day) - EPOCH).days * DAY_MS


def iso_day(ms):
    return (EPOCH + timedelta(days=int(ms // DAY_MS))).isoformat()


def next_day(day, d):
    return (date.fromisoformat(day) + timedelta(days=d)).isoformat()


def weekday(day):
    """0 — воскресенье, как getUTCDay() в JavaScript."""
    return (date.fromisoformat(day).weekday() + 1) % 7


def visit_days(day, interval):
    return [next_day(day, i * interval) for i in range(4 if interval else 1)]


def allowed_extras(service):
    return [k for k in EXTRAS if not (service == 'windows' and k == 'glass' or service == 'textile' and k == 'sofa')]


def js_round(x):
    """Math.round из JavaScript: половина округляется вверх."""
    return int(math.floor(x + 0.5))


def is_int(value):
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or isinstance(value, float) and value.is_integer()


def movable(v, now):
    return v['state'] == 'booked' and day_ms(v['day']) + v['start'] * 60000 - now >= DAY_MS


def quote(order, cfg, promo=0):
    kind, service = order.get('kind'), order.get('service')
    area, interval = order.get('area'), order.get('interval')
    check(isinstance(kind, str) and isinstance(service, str) and kind in KINDS and service in SERVICES,
          'Выберите объект и услугу')
    check(is_int(area) and 0 < area <= 2000, 'Введите площадь от 1 до 2 000 м²')
    check(is_int(interval) and interval in (0, 7, 14) and (not interval or service == 'regular'),
          'Подписка доступна для поддерживающей уборки')
    add = order.get('add')
    check(isinstance(add, dict), 'Проверьте допуслуги')
    area, interval = int(area), int(interval)
    rate, minimum = cfg['rates'][service], cfg['minimum'][service]
    base = max(minimum, js_round(area * rate * (100 + cfg['surcharge'][kind]) / 100))
    subtotal, work = base, math.ceil(area * 60 / SERVICES[service]['speed'])
    items = []
    for key, q in add.items():
        check(key in allowed_extras(service) and is_int(q) and 1 <= q <= 10, 'Проверьте количество допуслуг')
        q = int(q)
        cost = q * cfg['extra'][key]
        items.append({'key': key, 'q': q, 'cost': cost})
        subtotal += cost
        work += q * EXTRAS[key][1]
    discount = max(cfg['weekly'] if interval == 7 else cfg['fortnight'] if interval == 14 else 0, promo)
    cost = js_round(subtotal * (100 - discount) / 100)
    crew = max(1, math.ceil(work / 360))
    minutes = max(90, math.ceil(work / crew / 30) * 30)
    return {'base': base, 'items': items, 'subtotal': subtotal, 'discount': discount, 'cost': cost,
            'total': cost * (4 if interval else 1), 'crew': crew, 'minutes': minutes, 'rate': rate, 'min': minimum}


def index_busy(visits):
    """Занятые визиты по дням: так поиск времени не перебирает весь список."""
    by_day = {}
    for v in visits:
        by_day.setdefault(v['day'], []).append(v)
    return by_day


def available(cfg, busy, day, start, q, interval, now):
    if day_ms(day) + start * 60000 < now + 2 * 3600000:
        return None
    plans, minutes, buffer = [], q['minutes'], cfg['buffer']
    for d in visit_days(day, interval):
        wd, taken, team = weekday(d), busy.get(d, ()), []
        for p in cfg['staff']:
            if not (p['active'] and wd in p['days'] and d not in p['off']
                    and p['start'] * 60 <= start and p['end'] * 60 >= start + minutes):
                continue
            if any(p['id'] in b['team'] and start < b['end'] + buffer and start + minutes + buffer > b['start']
                   for b in taken):
                continue
            team.append(p['id'])
        if len(team) < q['crew']:
            return None
        plans.append({'day': d, 'start': start, 'end': start + minutes, 'team': team[:q['crew']]})
    return plans


def find_slots(cfg, busy, q, interval, now):
    days, today = [], iso_day(now)
    for i in range(30):
        d = next_day(today, i)
        times = [s for s in range(0, 1440, 30) if available(cfg, busy, d, s, q, interval, now)]
        if times:
            days.append({'date': d, 'times': times})
    return days


def _number(value, low, high):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high


def _clean_number(value):
    return int(value) if isinstance(value, float) and value.is_integer() else value


def validate_config(b, version):
    """Проверяет настройки из профиля админа и возвращает их в чистом виде."""
    check(isinstance(b, dict), 'Проверьте настройки')
    city, phone = b.get('city'), b.get('phone', '')
    check(isinstance(city, str) and 1 <= len(city.strip()) <= 60, 'Укажите город')
    check(isinstance(phone, str) and len(phone) <= 30, 'Проверьте телефон поддержки')

    def prices(name, keys, low, high, message):
        block = b.get(name)
        check(isinstance(block, dict) and all(k in block and _number(block[k], low, high) for k in keys), message)
        return {k: _clean_number(block[k]) for k in keys}

    positive = 'Цены должны быть положительными'
    cfg = {
        'city': city.strip(), 'phone': phone.strip(),
        'rates': prices('rates', SERVICES, 0.01, 1000000, positive),
        'minimum': prices('minimum', SERVICES, 0.01, 1000000, positive),
        'surcharge': prices('surcharge', KINDS, 0, 300, 'Проверьте наценки'),
        'extra': prices('extra', EXTRAS, 0.01, 1000000, positive),
    }
    for key in ('weekly', 'fortnight'):
        check(_number(b.get(key), 0, 80), 'Проверьте скидки')
        cfg[key] = _clean_number(b[key])
    check(is_int(b.get('buffer', 30)) and 0 <= b.get('buffer', 30) <= 240, 'Проверьте перерыв между заказами')
    cfg['buffer'] = int(b.get('buffer', 30))

    staff, ids = b.get('staff'), set()
    check(isinstance(staff, list) and len(staff) <= 200, 'Проверьте список клинеров')
    cfg['staff'] = []
    for p in staff:
        check(isinstance(p, dict) and is_int(p.get('id')) and p['id'] > 0 and int(p['id']) not in ids,
              'Проверьте список клинеров')
        ids.add(int(p['id']))
        name = p.get('name')
        check(isinstance(name, str) and 1 <= len(name.strip()) <= 60, 'Укажите имя клинера')
        start, end = p.get('start'), p.get('end')
        check(_number(start, 0, 24) and _number(end, 0, 24) and start < end, 'Проверьте время смены')
        days, off = p.get('days'), p.get('off', [])
        check(isinstance(days, list) and all(is_int(d) and 0 <= d <= 6 for d in days), 'Проверьте рабочие дни')
        check(isinstance(off, list) and len(off) <= 400 and all(is_day(d) for d in off), 'Даты выходных — через запятую, в виде 2027-01-01')
        cfg['staff'].append({'id': int(p['id']), 'name': name.strip(), 'active': p.get('active') is True,
                             'start': _clean_number(start), 'end': _clean_number(end),
                             'days': sorted({int(d) for d in days}), 'off': sorted(set(off))})

    promos, codes = b.get('promos'), set()
    check(isinstance(promos, list) and len(promos) <= 100, 'Проверьте промокоды')
    cfg['promos'] = []
    for p in promos:
        check(isinstance(p, dict) and isinstance(p.get('code'), str), 'Проверьте промокоды')
        code = p['code'].strip().upper()
        check(1 <= len(code) <= 30 and code.replace('-', '').replace('_', '').isalnum(),
              'Промокод — буквы и цифры, до 30 знаков')
        check(code not in codes, 'Промокод %s повторяется' % code)
        check(_number(p.get('discount'), 0, 80), 'Проверьте скидки')
        codes.add(code)
        cfg['promos'].append({'code': code, 'discount': _clean_number(p['discount']), 'active': p.get('active') is True})
    cfg['version'] = version
    return cfg
