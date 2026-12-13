"""Настройки сервера: из файла server/.env и переменных окружения."""
import os
import re
import secrets
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
APP_DIR = SERVER_DIR.parent


def read_env_file(path):
    values = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        values[key.strip()] = value
    return values


def normalize_phone(value):
    """Номер в виде +79XXXXXXXXX или None, если это не мобильный номер России."""
    digits = re.sub(r'\D', '', str(value or ''))
    if len(digits) == 11 and digits[0] in '78':
        digits = digits[1:]
    return '+7' + digits if re.fullmatch(r'9\d{9}', digits) else None


def flag(value, default):
    if value is None or value == '':
        return default
    return value.strip().lower() in ('1', 'true', 'yes', 'on', 'да')


class Settings:
    def __init__(self, env):
        self.mode = env.get('MODE', 'dev').strip().lower()
        self.production = self.mode == 'production'
        self.host = env.get('HOST', '127.0.0.1')
        self.port = int(env.get('PORT', '8080'))
        self.app_dir = Path(env.get('APP_DIR') or APP_DIR)
        self.data_dir = Path(env.get('DATA_DIR') or SERVER_DIR / 'data')
        self.pages_dir = Path(env.get('PAGES_DIR') or SERVER_DIR / 'pages')
        self.admin_phones = {p for p in (normalize_phone(x) for x in env.get('ADMIN_PHONES', '').split(',')) if p}
        self.sms_provider = env.get('SMS_PROVIDER', 'console').strip().lower()
        self.smsru_api_id = env.get('SMSRU_API_ID', '').strip()
        self.sms_from = env.get('SMS_FROM', '').strip()
        self.sms_daily_limit = int(env.get('SMS_DAILY_LIMIT', '200'))
        self.company = env.get('COMPANY', '').strip()
        self.policy_url = env.get('POLICY_URL', '').strip()
        self.consent_url = env.get('CONSENT_URL', '').strip()
        self.public_origin = env.get('PUBLIC_ORIGIN', '').strip().rstrip('/')
        self.cookie_secure = flag(env.get('COOKIE_SECURE'), self.production)
        self.trust_proxy = flag(env.get('TRUST_PROXY'), self.production)
        self.telegram_token = env.get('TELEGRAM_BOT_TOKEN', '').strip()
        self.telegram_chat = env.get('TELEGRAM_CHAT_ID', '').strip()
        self.backup_keep = int(env.get('BACKUP_KEEP', '30'))
        self.secret = b''

    def problems(self):
        """Что мешает запустить сервер для настоящих клиентов."""
        found = []
        if self.mode not in ('dev', 'production'):
            found.append('MODE должен быть dev или production')
        if self.sms_provider not in ('console', 'smsru'):
            found.append('SMS_PROVIDER должен быть console или smsru')
        if self.sms_provider == 'smsru' and not self.smsru_api_id:
            found.append('Для SMS_PROVIDER=smsru укажите SMSRU_API_ID')
        if self.sms_provider == 'console' and self.host not in ('127.0.0.1', 'localhost', '::1'):
            found.append('Без СМС (SMS_PROVIDER=console) сервер можно запускать только для проверки на своём компьютере: HOST=127.0.0.1')
        if self.production:
            if not self.admin_phones:
                found.append('Укажите хотя бы один номер админа в ADMIN_PHONES')
            if self.sms_provider == 'console':
                found.append('В рабочем режиме коды должны уходить по СМС: SMS_PROVIDER=smsru')
            for name, value in (('COMPANY', self.company), ('POLICY_URL', self.policy_url),
                                ('CONSENT_URL', self.consent_url), ('PUBLIC_ORIGIN', self.public_origin)):
                if not value:
                    found.append('Укажите %s' % name)
        if bool(self.telegram_token) != bool(self.telegram_chat):
            found.append('Для уведомлений в Telegram нужны и TELEGRAM_BOT_TOKEN, и TELEGRAM_CHAT_ID')
        return found

    def load_secret(self):
        """Ключ для проверки кодов: создаётся при первом запуске и хранится рядом с базой."""
        path = self.data_dir / 'secret.key'
        if not path.exists():
            path.write_text(secrets.token_hex(32))
            os.chmod(path, 0o600)
        self.secret = path.read_text().strip().encode()


def load(env_file=None, overrides=None):
    env = read_env_file(Path(env_file) if env_file else SERVER_DIR / '.env')
    env.update({k: v for k, v in os.environ.items() if k.isupper()})
    env.update(overrides or {})
    return Settings(env)
