"""Создаёт образцы расчётов для сверки сервера с приложением.

    python3 tests/make_fixture.py

Пишет tests/fixtures/parity.json. Затем откройте tests/parity.html
(см. README): страница посчитает те же образцы кодом из index.html
и покажет расхождения, если они есть.
"""
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from chistyakov.core import (ApiError, EXTRAS, KINDS, SERVICES, default_config, find_slots,  # noqa: E402
                             index_busy, iso_day, next_day, quote)


def moscow(y, m, d, hh, mm):
    return int(datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp() * 1000)


def variants():
    base = default_config()
    odd = default_config()
    odd['rates'].update(regular=37.5, deep=101, windows=333)
    odd['minimum'].update(regular=1999, deep=2500)
    odd['surcharge'].update(house=7, office=12)
    odd['weekly'], odd['fortnight'], odd['buffer'] = 12.5, 7, 45
    return [base, odd]


def make_order(rng):
    service = rng.choice(list(SERVICES))
    order = {'kind': rng.choice(list(KINDS)), 'service': service,
             'area': rng.choice([rng.randint(1, 120), rng.randint(1, 500), rng.randint(1, 2000)]),
             'interval': rng.choice([0, 0, 0, 7, 14]) if service == 'regular' else 0, 'add': {}}
    for key in rng.sample(list(EXTRAS), rng.randint(0, 3)):
        order['add'][key] = rng.randint(1, 4)
    return order


def main():
    rng = random.Random(20261213)
    cfgs = variants()
    cases = {'configs': cfgs, 'quote': [], 'slots': []}
    for _ in range(160):
        order, c = make_order(rng), rng.randrange(len(cfgs))
        roll = rng.random()
        if roll < .05:
            order['area'] = rng.choice([0, 2001, 12.5])
        elif roll < .09:
            order['interval'] = 7
        elif roll < .12:
            order['add'] = {'glass': 2} if order['service'] == 'windows' else {'oven': 11}
        promo = rng.choice([0, 0, 0, 5, 10, 20, 50])
        try:
            out = {'q': quote(order, cfgs[c], promo)}
        except ApiError as e:
            out = {'error': str(e)}
        cases['quote'].append({'order': order, 'cfg': c, 'promo': promo, 'out': out})
    for i in range(6):
        cfg = cfgs[i % 2]
        now = moscow(2026, 12, 14 + i * 3, 7 + i * 2, 17 * i % 60)
        today, busy = iso_day(now), []
        for _ in range(rng.randint(10, 60)):
            start = rng.randrange(8 * 60, 19 * 60, 30)
            busy.append({'day': next_day(today, rng.randint(0, 34)), 'start': start, 'end': start + rng.choice([90, 120, 180, 270]),
                         'team': rng.sample([p['id'] for p in cfg['staff']], rng.randint(1, 3))})
        order = make_order(rng)
        order['area'] = min(order['area'], 400)
        q = quote(order, cfg)
        interval = order['interval']
        cases['slots'].append({'cfg': i % 2, 'now': now, 'busy': busy, 'q': q, 'interval': interval,
                               'out': find_slots(cfg, index_busy(busy), q, interval, now)})
    target = Path(__file__).resolve().parent / 'fixtures' / 'parity.json'
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(cases, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
    print('Записано %d расчётов цены и %d расписаний в %s' % (len(cases['quote']), len(cases['slots']), target))


if __name__ == '__main__':
    main()
