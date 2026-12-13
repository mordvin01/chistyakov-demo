import json
import re
import unittest
from pathlib import Path

from chistyakov.core import ApiError, default_config, find_slots, index_busy, quote, validate_config

FIXTURE = json.loads((Path(__file__).resolve().parent / 'fixtures' / 'parity.json').read_text(encoding='utf-8'))


class Parity(unittest.TestCase):
    """Сервер считает так же, как приложение (образцы сверены через tests/parity.html)."""

    def test_quotes(self):
        for i, c in enumerate(FIXTURE['quote']):
            try:
                got = {'q': quote(c['order'], FIXTURE['configs'][c['cfg']], c['promo'])}
            except ApiError as e:
                got = {'error': str(e)}
            self.assertEqual(got, c['out'], 'расчёт №%d' % (i + 1))

    def test_slots(self):
        for i, c in enumerate(FIXTURE['slots']):
            got = find_slots(FIXTURE['configs'][c['cfg']], index_busy(c['busy']), c['q'], c['interval'], c['now'])
            self.assertEqual(got, c['out'], 'расписание №%d' % (i + 1))


class Config(unittest.TestCase):
    def test_default_passes(self):
        cfg = default_config()
        self.assertEqual(validate_config(cfg, 2)['version'], 2)

    def test_promo_codes_upper_and_unique(self):
        cfg = default_config()
        cfg['promos'] = [{'code': ' spring5 ', 'discount': 5, 'active': True}]
        self.assertEqual(validate_config(cfg, 2)['promos'][0]['code'], 'SPRING5')
        cfg['promos'].append({'code': 'SPRING5', 'discount': 7, 'active': True})
        with self.assertRaises(ApiError):
            validate_config(cfg, 2)

    def test_rejects_bad_values(self):
        for change in (lambda c: c['rates'].update(regular=0), lambda c: c['staff'][0].update(start=20, end=10),
                       lambda c: c['staff'][0].update(off=['завтра']), lambda c: c.update(weekly=95),
                       lambda c: c['minimum'].pop('deep'), lambda c: c['extra'].update(oven=None)):
            cfg = default_config()
            change(cfg)
            with self.assertRaises(ApiError):
                validate_config(cfg, 2)


class Release(unittest.TestCase):
    def test_build_matches_service_worker(self):
        root = Path(__file__).resolve().parents[2]
        page = re.search(r"const BUILD='([^']+)'", (root / 'index.html').read_text(encoding='utf-8'))
        worker = re.search(r"const CACHE = '([^']+)'", (root / 'sw.js').read_text(encoding='utf-8'))
        self.assertTrue(page and worker)
        self.assertEqual(page.group(1), worker.group(1), 'BUILD в index.html и CACHE в sw.js меняются вместе')


if __name__ == '__main__':
    unittest.main()
