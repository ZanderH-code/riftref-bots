"""Proactive QQ private-message sender and shared passive queue flush."""
import asyncio
import logging
from urllib.parse import quote
import time

import notify_text

LOG = logging.getLogger('riftref')
API = 'https://api.sgroup.qq.com'
AUTH_API = 'https://bots.qq.com'
MAX_MESSAGE_BYTES = 1800


class NotifySendError(RuntimeError):
    """Delivery failure with safe metadata only (never OpenID or token)."""

    def __init__(self, reason, status=None, code=None, retryable=False):
        self.reason = reason
        self.status = status
        self.code = code if isinstance(code, int) else None
        self.retryable = bool(retryable)
        super().__init__(f'通知发送失败: {reason}' + (
            f' (HTTP {status})' if status is not None else '') + (
            f', code={self.code}' if self.code is not None else ''))


def map_error(status, code=None):
    if code in (304031,):
        return NotifySendError('user_closed', status, code)
    if code in (304049, 40034100):
        return NotifySendError('rate_recipient', status, code, retryable=True)
    if code in (304050,):
        return NotifySendError('rate_global', status, code, retryable=True)
    if code in (40054005,):
        return NotifySendError('duplicate', status, code)
    if status in (401, 403):
        return NotifySendError('auth', status, code)
    if status == 429:
        return NotifySendError('rate_global', status, code, retryable=True)
    if status is not None and status >= 500:
        return NotifySendError('transient', status, code, retryable=True)
    return NotifySendError('platform', status, code)


class ProactiveSender:
    def __init__(self, session, appid, secret, *, api=None, auth_api=None,
                 token_provider=None, clock=time.monotonic):
        self.session = session
        self.appid = appid
        self.secret = secret
        self.api = (api or API).rstrip('/')
        self.auth_api = (auth_api or AUTH_API).rstrip('/')
        self.token_provider = token_provider
        self.clock = clock
        self.token = None
        self.expires = 0.0
        self.token_lock = asyncio.Lock()

    async def access_token(self, force=False):
        if self.token_provider is not None:
            return await self.token_provider(force)
        if not force and self.token and self.clock() < self.expires:
            return self.token
        async with self.token_lock:
            if not force and self.token and self.clock() < self.expires:
                return self.token
            try:
                async with self.session.post(
                        self.auth_api + '/app/getAppAccessToken',
                        json={'appId': self.appid, 'clientSecret': self.secret},
                        allow_redirects=False) as response:
                    status = getattr(response, 'status', 0)
                    data = await response.json()
            except Exception as error:
                raise NotifySendError('auth', getattr(error, 'status', None),
                                      retryable=True) from None
            if status >= 400:
                raise map_error(status)
            token = data.get('access_token') if isinstance(data, dict) else None
            expires_in = data.get('expires_in') if isinstance(data, dict) else None
            if isinstance(expires_in, str) and expires_in.isdigit():
                expires_in = int(expires_in)
            if (not isinstance(token, str) or not token
                    or not isinstance(expires_in, int) or isinstance(expires_in, bool)
                    or expires_in <= 0):
                raise NotifySendError('auth', status)
            self.token = token
            self.expires = self.clock() + max(1, expires_in - 120)
            return token

    async def send_proactive(self, openid, text):
        """Send one proactive C2C text; never include reply identifiers."""
        if not isinstance(openid, str) or not openid or len(openid) > 256:
            raise NotifySendError('unbound')
        if not isinstance(text, str) or not text.strip():
            raise NotifySendError('empty')
        text = notify_text.truncate_utf8(text.strip(), MAX_MESSAGE_BYTES)
        token = await self.access_token()
        endpoint = f'{self.api}/v2/users/{quote(openid, safe="")}/messages'
        payload = {'content': text, 'msg_type': 0}
        try:
            async with self.session.post(
                    endpoint, json=payload,
                    headers={'Authorization': 'QQBot ' + token},
                    allow_redirects=False) as response:
                status = getattr(response, 'status', 0)
                try:
                    data = await response.json()
                except Exception:
                    data = None
        except NotifySendError:
            raise
        except Exception:
            raise NotifySendError('transient', retryable=True) from None
        code = data.get('code') if isinstance(data, dict) else None
        if isinstance(code, str) and code.lstrip('-').isdigit():
            code = int(code)
        if not isinstance(code, int) or isinstance(code, bool):
            code = None
        if not 200 <= status < 300 or (code is not None and code != 0):
            raise map_error(status, code)
        return {'status': status}


async def flush_passive(store, send_text, limit=3):
    """Send queued items through ``send_text`` and acknowledge each success.

    The callback receives the already formatted text.  A callback exception
    stops the flush without acknowledging that item; earlier successful items
    stay acknowledged so a retry cannot duplicate them.
    """
    items = store.peek(max(1, int(limit)))
    sent = 0
    for index, item in enumerate(items, 1):
        text = notify_text.format_item(item, index, len(items))
        await send_text(text)
        try:
            store.record_sent(item['key'])
        except Exception as error:
            LOG.warning('通知去重状态写入失败 (%s)', type(error).__name__)
        try:
            store.ack([item['id']])
        except Exception as error:
            LOG.warning('通知队列确认写入失败 (%s)', type(error).__name__)
        sent += 1
    return sent
