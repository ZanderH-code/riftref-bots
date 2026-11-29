"""Loopback-only HTTP entrypoint for local website notifications."""
import hmac
import json
import logging

from aiohttp import web

LOG = logging.getLogger('riftref')
MAX_REQUEST_BYTES = 64 * 1024


def _bearer_token(request):
    value = request.headers.get('Authorization', '')
    if not isinstance(value, str) or not value.startswith('Bearer '):
        return None
    token = value[7:].strip()
    return token or None


def create_app(backend, token):
    """Build the aiohttp app.

    ``backend`` only needs ``async submit(payload) -> (status, body)`` and
    ``health() -> dict``.  It is responsible for binding, queueing and QQ
    delivery; this module only enforces the local API contract.
    """
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError('通知 API 令牌无效')

    async def healthz(request):
        try:
            payload = backend.health()
        except Exception:
            payload = {'ok': False}
        payload = dict(payload) if isinstance(payload, dict) else {'ok': False}
        payload.setdefault('ok', True)
        return web.json_response(payload)

    async def notify(request):
        supplied = _bearer_token(request)
        if supplied is None or not hmac.compare_digest(
                supplied.encode('utf-8'), token.encode('utf-8')):
            return web.json_response({'error': 'unauthorized'}, status=401)
        length = request.content_length
        if length is not None and length > MAX_REQUEST_BYTES:
            return web.json_response({'error': 'request_too_large'}, status=400)
        try:
            raw = await request.content.read(MAX_REQUEST_BYTES + 1)
        except Exception:
            return web.json_response({'error': 'invalid_request'}, status=400)
        if len(raw) > MAX_REQUEST_BYTES:
            return web.json_response({'error': 'request_too_large'}, status=400)
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeError):
            return web.json_response({'error': 'invalid_json'}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({'error': 'invalid_json'}, status=400)
        try:
            status, body = await backend.submit(payload)
        except Exception as error:
            LOG.warning('通知请求处理失败 (%s)', type(error).__name__)
            return web.json_response({'error': 'unavailable'}, status=503)
        if not isinstance(status, int) or not 200 <= status < 600:
            status = 500
        if not isinstance(body, dict):
            body = {}
        return web.json_response(body, status=status)

    app = web.Application(client_max_size=MAX_REQUEST_BYTES)
    app.router.add_get('/healthz', healthz)
    app.router.add_post('/notify', notify)
    return app
