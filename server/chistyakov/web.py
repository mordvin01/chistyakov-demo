"""HTTP-сервер: отдаёт приложение и принимает запросы /api/..."""
import hashlib
import json
import logging
import re
import signal
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from . import settings as settings_module
from .api import Api, Context
from .core import ApiError
from .messaging import Notifier, make_sender
from .store import Store

log = logging.getLogger('chistyakov')

MAX_BODY = 64 * 1024
API_ROUTE = re.compile(r'^/api/((?:manager/)?[a-z]+)$')
APP_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src 'self' data:; "
           "manifest-src 'self'; worker-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
           "frame-ancestors 'none'")
PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'"
TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
         '.webmanifest': 'application/manifest+json', '.png': 'image/png', '.svg': 'image/svg+xml',
         '.ico': 'image/x-icon'}


def server_page(app_dir):
    """index.html в режиме настоящего сервера: запросы уходят на /api, а не во встроенное демо."""
    html = (app_dir / 'index.html').read_text(encoding='utf-8')
    for old, new in (("connect-src 'none'", "connect-src 'self'"),
                     ('<meta charset="UTF-8">', '<meta charset="UTF-8"><meta name="chistyakov-server" content="1">')):
        if old not in html:
            raise SystemExit('В index.html не найдено «%s»: сервер не может переключить приложение' % old)
        html = html.replace(old, new, 1)
    return html.encode('utf-8')


def load_files(settings):
    app = settings.app_dir
    files = {'/': (server_page(app), TYPES['.html'], 'no-cache', APP_CSP)}
    files['/index.html'] = files['/']
    files['/favicon.ico'] = ((app / 'icons' / 'icon-192.png').read_bytes(), TYPES['.png'], 'public, max-age=604800', None)
    for name, cache in (('sw.js', 'no-cache'), ('manifest.webmanifest', 'no-cache')):
        files['/' + name] = ((app / name).read_bytes(), TYPES['.' + name.split('.')[-1]], cache, None)
    for path in sorted((app / 'icons').iterdir()):
        if path.suffix in TYPES:
            files['/icons/' + path.name] = (path.read_bytes(), TYPES[path.suffix], 'public, max-age=604800', None)
    if settings.pages_dir.is_dir():  # политика, согласие и другие свои страницы
        for path in sorted(settings.pages_dir.glob('*.html')):
            files['/' + path.name] = (path.read_bytes(), TYPES['.html'], 'no-cache', PAGE_CSP)
    return {k: (body, ctype, cache, csp, '"%s"' % hashlib.sha256(body).hexdigest()[:32])
            for k, (body, ctype, cache, csp) in files.items()}


class RateLimit:
    """Не больше limit запросов с одного адреса за window секунд."""

    def __init__(self, limit=240, window=60):
        self.limit, self.window, self.hits, self.lock = limit, window, defaultdict(deque), threading.Lock()

    def allow(self, key):
        now = time.monotonic()
        with self.lock:
            q = self.hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self.hits) > 50000:
                self.hits.clear()
            return True


class Handler(BaseHTTPRequestHandler):
    server_version = 'chistyakov'
    sys_version = ''
    protocol_version = 'HTTP/1.1'
    timeout = 30

    def log_message(self, fmt, *args):
        log.info('%s %s', self.client_ip(), fmt % args)

    def log_error(self, fmt, *args):
        if 'timed out' not in fmt % args:  # простаивающее соединение закрылось само — это не ошибка
            log.warning('%s %s', self.client_ip(), fmt % args)

    def client_ip(self):
        if self.server.settings.trust_proxy:
            forwarded = self.headers.get('X-Forwarded-For', '')
            if forwarded:
                return forwarded.split(',')[-1].strip()
        return self.client_address[0]

    def common_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'DENY')

    def reply(self, status, body, ctype, extra=()):
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.common_headers()
        for key, value in extra:
            self.send_header(key, value)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def reply_json(self, status, data, extra=()):
        body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.reply(status, body, 'application/json; charset=utf-8', (('Cache-Control', 'no-store'),) + tuple(extra))

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/healthz':
            return self.reply(200, b'ok', 'text/plain; charset=utf-8', (('Cache-Control', 'no-store'),))
        found = self.server.files.get(path)
        if found is None:
            return self.reply(404, 'Страница не найдена'.encode(), 'text/plain; charset=utf-8')
        body, ctype, cache, csp, etag = found
        extra = [('Cache-Control', cache), ('ETag', etag)]
        if csp:
            extra.append(('Content-Security-Policy', csp))
        if self.headers.get('If-None-Match') == etag:
            self.send_response(304)
            for key, value in extra:
                self.send_header(key, value)
            self.common_headers()
            self.send_header('Content-Length', '0')
            return self.end_headers()
        self.reply(200, body, ctype, extra)

    def do_POST(self):
        match = API_ROUTE.match(urlsplit(self.path).path)
        if not match:
            return self.reply_json(404, {'error': 'Нет такого запроса'})
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return self.reply_json(411, {'error': 'Некорректный запрос'})
        if length > MAX_BODY:
            self.close_connection = True
            return self.reply_json(413, {'error': 'Слишком большой запрос'})
        raw = self.rfile.read(length)
        settings, ip = self.server.settings, self.client_ip()
        if not self.server.limit.allow(ip):
            return self.reply_json(429, {'error': 'Слишком много запросов. Подождите минуту'})
        origin = self.headers.get('Origin')
        if origin:
            expected = settings.public_origin or None
            if expected and origin != expected or not expected and urlsplit(origin).netloc != self.headers.get('Host'):
                return self.reply_json(403, {'error': 'Запрос с чужого сайта'})
        if not (self.headers.get('Content-Type') or '').startswith('application/json'):
            return self.reply_json(415, {'error': 'Некорректный запрос'})
        try:
            body = json.loads(raw.decode('utf-8'))
        except ValueError:
            return self.reply_json(400, {'error': 'Некорректный запрос'})
        if not isinstance(body, dict):
            return self.reply_json(400, {'error': 'Некорректный запрос'})
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie') or '')
        except Exception:
            pass
        token = cookie['sid'].value if 'sid' in cookie else ''
        try:
            result, cookie_action = self.server.api.handle(match.group(1), body, Context(ip, token))
        except ApiError as e:
            return self.reply_json(e.status, {'error': str(e)})
        except Exception:
            log.exception('Ошибка при обработке %s', match.group(1))
            return self.reply_json(500, {'error': 'Ошибка на сервере. Попробуйте ещё раз'})
        extra = []
        if cookie_action:
            secure = '; Secure' if settings.cookie_secure else ''
            if cookie_action[0] == 'set':
                extra.append(('Set-Cookie', 'sid=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s'
                              % (cookie_action[1], cookie_action[2], secure)))
            else:
                extra.append(('Set-Cookie', 'sid=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax%s' % secure))
        self.reply_json(200, result, extra)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def maintenance(settings, store, stop):
    """Раз в час чистит старые сессии и коды, раз в сутки делает копию базы."""
    backups = settings.data_dir / 'backups'
    backups.mkdir(exist_ok=True)
    while not stop.is_set():
        try:
            store.cleanup(int(time.time() * 1000))
            copies = sorted(backups.glob('chistyakov-*.sqlite3'))
            if not copies or time.time() - copies[-1].stat().st_mtime > 20 * 3600:
                target = backups / ('chistyakov-%s.sqlite3' % datetime.now().strftime('%Y%m%d-%H%M'))
                store.backup(str(target))
                log.info('Резервная копия: %s', target.name)
                copies = sorted(backups.glob('chistyakov-*.sqlite3'))
            for old in copies[:-settings.backup_keep]:
                old.unlink()
        except Exception:
            log.exception('Обслуживание базы не удалось')
        stop.wait(3600)


def build(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.load_secret()
    store = Store(str(settings.data_dir / 'chistyakov.sqlite3'))
    api = Api(settings, store, make_sender(settings), Notifier(settings.telegram_token, settings.telegram_chat))
    server = Server((settings.host, settings.port), Handler)
    server.settings, server.api, server.files, server.limit = settings, api, load_files(settings), RateLimit()
    return server, store


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s', stream=sys.stdout)
    settings = settings_module.load()
    problems = settings.problems()
    if problems:
        print('Сервер не запущен. Исправьте настройки в server/.env:\n- ' + '\n- '.join(problems), file=sys.stderr)
        sys.exit(2)
    server, store = build(settings)
    stop = threading.Event()
    threading.Thread(target=maintenance, args=(settings, store, stop), daemon=True).start()

    def shutdown(*_):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    log.info('ЧИСТЯКОВ: %s режим, http://%s:%d, коды: %s, админов: %d', settings.mode, settings.host, settings.port,
             settings.sms_provider, len(settings.admin_phones))
    if settings.sms_provider == 'console':
        log.info('Коды входа не отправляются по СМС: они показываются на экране и пишутся сюда')
    server.serve_forever()
    server.server_close()
    log.info('Сервер остановлен')
