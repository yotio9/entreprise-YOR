import base64
import json
import logging
import re
from email.utils import parseaddr
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.mail.backends.base import BaseEmailBackend

logger = logging.getLogger(__name__)

BREVO_EMAIL_API_URL = 'https://api.brevo.com/v3/smtp/email'


def _brevo_error_description(error):
    details = []
    try:
        response_data = json.loads(error.read().decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        response_data = {}

    if isinstance(response_data, dict):
        code = response_data.get('code')
        message = response_data.get('message')
        if code:
            details.append(f'code={code}')
        if message:
            safe_message = ' '.join(str(message).split())
            safe_message = re.sub(
                r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}',
                '[email redacted]',
                safe_message,
            )
            details.append(f'message={safe_message}')

    suffix = f"; {'; '.join(details)}" if details else ''
    return f'Brevo API rejected the email with HTTP status {error.code}{suffix}.'


def _address_payload(address):
    name, email = parseaddr(address)
    if not email:
        raise ValueError('Email address is invalid.')
    result = {'email': email}
    if name:
        result['name'] = name
    return result


def _attachment_payload(attachment):
    if isinstance(attachment, tuple):
        filename, content = attachment[:2]
    else:
        filename = attachment.get_filename()
        content = attachment.get_payload(decode=True)

    if not filename or content is None:
        raise ValueError('Email attachment must have a filename and content.')
    if isinstance(content, str):
        content = content.encode()
    return {
        'name': filename,
        'content': base64.b64encode(content).decode('ascii'),
    }


class BrevoEmailBackend(BaseEmailBackend):
    """Deliver Django email messages through Brevo's HTTPS transactional API."""

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        if not settings.BREVO_API_KEY:
            raise ImproperlyConfigured('BREVO_API_KEY is required for the Brevo API email backend.')

        sent = 0
        for message in email_messages:
            try:
                self._send(message)
            except Exception:
                if not self.fail_silently:
                    raise
                logger.exception('Could not send email through the Brevo API.')
            else:
                sent += 1
        return sent

    def _send(self, message):
        sender = _address_payload(message.from_email or settings.DEFAULT_FROM_EMAIL)
        payload = {
            'sender': sender,
            'to': [_address_payload(address) for address in message.to],
            'subject': message.subject,
        }

        if message.cc:
            payload['cc'] = [_address_payload(address) for address in message.cc]
        if message.bcc:
            payload['bcc'] = [_address_payload(address) for address in message.bcc]
        if message.reply_to:
            payload['replyTo'] = _address_payload(message.reply_to[0])
        if message.extra_headers:
            payload['headers'] = message.extra_headers

        html_content = next(
            (content for content, mimetype in getattr(message, 'alternatives', [])
             if mimetype == 'text/html'),
            None,
        )
        if message.content_subtype == 'html':
            payload['htmlContent'] = message.body
        elif html_content is not None:
            payload['htmlContent'] = html_content
        else:
            payload['textContent'] = message.body

        if message.attachments:
            payload['attachment'] = [
                _attachment_payload(attachment)
                for attachment in message.attachments
            ]

        request = Request(
            BREVO_EMAIL_API_URL,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'api-key': settings.BREVO_API_KEY,
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            method='POST',
        )

        try:
            with urlopen(request, timeout=settings.EMAIL_TIMEOUT) as response:
                if not 200 <= response.status < 300:
                    raise RuntimeError(
                        f'Brevo API returned unexpected HTTP status {response.status}.'
                    )
        except HTTPError as error:
            raise RuntimeError(_brevo_error_description(error)) from error
        except (URLError, TimeoutError, OSError) as error:
            raise RuntimeError('Could not connect to the Brevo email API over HTTPS.') from error
