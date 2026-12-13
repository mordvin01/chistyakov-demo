"""Отправка кодов по СМС и уведомлений админу в Telegram."""
import json
import logging
import threading
import urllib.parse
import urllib.request

log = logging.getLogger('chistyakov')


class SendError(Exception):
    pass


class ConsoleSender:
    """Для проверки на своём компьютере: код пишется в журнал сервера и показывается на экране."""
    shows_code = True

    def send(self, phone, text):
        log.info('СМС на %s: %s', phone, text)


class SmsRuSender:
    """SMS.ru: https://sms.ru/api/send"""
    shows_code = False
    url = 'https://sms.ru/sms/send'

    def __init__(self, api_id, sender=''):
        self.api_id, self.sender = api_id, sender

    def send(self, phone, text):
        form = {'api_id': self.api_id, 'to': phone.lstrip('+'), 'msg': text, 'json': '1'}
        if self.sender:
            form['from'] = self.sender
        req = urllib.request.Request(self.url, data=urllib.parse.urlencode(form).encode(), method='POST')
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                answer = json.loads(resp.read().decode('utf-8'))
        except Exception as e:  # сеть, таймаут, неожиданный ответ
            raise SendError('SMS.ru недоступен: %s' % e) from e
        item = (answer.get('sms') or {}).get(phone.lstrip('+')) or {}
        if answer.get('status') != 'OK' or item.get('status') != 'OK':
            raise SendError('SMS.ru не принял сообщение: %s' % (item.get('status_text') or answer.get('status_text')))


def make_sender(settings):
    if settings.sms_provider == 'smsru':
        return SmsRuSender(settings.smsru_api_id, settings.sms_from)
    return ConsoleSender()


class Notifier:
    """Сообщения админу в Telegram о новых заказах, переносах и отменах. Без токена молчит."""

    def __init__(self, token='', chat=''):
        self.token, self.chat = token, chat

    def __call__(self, text):
        if not self.token:
            return
        threading.Thread(target=self._send, args=(text,), daemon=True).start()

    def _send(self, text):
        data = urllib.parse.urlencode({'chat_id': self.chat, 'text': text, 'disable_web_page_preview': 'true'}).encode()
        try:
            urllib.request.urlopen('https://api.telegram.org/bot%s/sendMessage' % self.token, data=data, timeout=15).close()
        except Exception as e:
            log.warning('Не удалось отправить уведомление в Telegram: %s', e)
