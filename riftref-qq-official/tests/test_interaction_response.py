import json
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
import qqbot
from tests.test_buttons import CARD, interaction


class Response:
    def __init__(self, status=200, body=b'', content_type='application/json'):
        self.status = status
        self.body = body
        self.headers = {'Content-Type': content_type}
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass
    async def read(self): return self.body
    async def json(self):
        if self.headers['Content-Type'] != 'application/json':
            raise aiohttp.ContentTypeError(None, (), message='bad type')
        return json.loads(self.body)


async def old_response_data(resp):
    # The two RuntimeError branches as they stood before round 14.
    try:
        data = await resp.json()
    except (ValueError, aiohttp.ContentTypeError):
        if 200 <= resp.status < 300 and resp.status != 204:
            raise RuntimeError('QQ 响应格式无效') from None
        data = {}
    if not isinstance(data, dict):
        raise RuntimeError('QQ 响应格式无效')
    return data


class InteractionResponseTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_ack_runtimeerror_sources(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        # Old response_data was used for both token and interaction HTTP responses.
        for body, content_type in [(b'', 'application/json'), (b'{}', 'text/plain'),
                                   (b'[]', 'application/json')]:
            with self.subTest(body=body, content_type=content_type):
                with self.assertRaisesRegex(RuntimeError, 'QQ 响应格式无效'):
                    await old_response_data(Response(body=body, content_type=content_type))
        # Old access_token explicitly raised RuntimeError for an absent token.
        class Session:
            def post(self, *args, **kwargs): return Response(body=b'{}')
        bot.session = Session()
        with self.assertRaisesRegex(RuntimeError, 'access_token'):
            await bot.access_token()
        # A transport/library RuntimeError also propagated to the same handler.
        async def old_request():
            raise RuntimeError('transport closed')
        with self.assertRaisesRegex(RuntimeError, 'transport closed'):
            await old_request()
        self.assertEqual(await old_response_data(Response(body=b'{}')), {})

    async def test_other_endpoints_remain_strict_and_hide_response(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        for context in ('GET /gateway', 'POST /app/getAppAccessToken', 'POST /v2/groups/{openid}/files'):
            for body, typ in [(b'plain fake-token https://signed.example/secret', 'text/plain'),
                              (b'[]', 'application/json'), (b'', 'application/json')]:
                with self.subTest(context=context, body=body):
                    with self.assertRaises(RuntimeError) as caught:
                        await bot.response_data(Response(body=body, content_type=typ), context)
                    self.assertIn(context, str(caught.exception))
                    self.assertNotIn('fake-token', str(caught.exception))
                    self.assertNotIn('signed.example', str(caught.exception))

    async def test_invalid_ack_is_not_sent_and_body_not_logged(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.access_token = AsyncMock(return_value='synthetic')
        bot.send = AsyncMock()
        class Session:
            def request(self, *args, **kwargs):
                return Response(body=b'fake-token https://signed.example/private secret-body', content_type='text/plain')
        bot.session = Session()
        with patch('qqbot.migrated_search') as search, self.assertLogs('riftref', level='DEBUG') as logs:
            await bot.dispatch(interaction('invalid-body'))
        bot.send.assert_not_awaited()
        search.assert_not_called()
        output = '\n'.join(logs.output)
        self.assertIn('body_bytes=', output)
        self.assertIn('empty=False', output)
        self.assertIn('stage=interaction-ack', output)
        for value in ('fake-token', 'signed.example', 'secret-body', 'invalid-body'):
            self.assertNotIn(value, output)

    async def test_missing_fields_have_endpoint_context(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        class Session:
            def post(self, *args, **kwargs): return Response(body=b'{}')
        bot.session = Session()
        with self.assertRaisesRegex(RuntimeError, 'access_token'):
            await bot.access_token()
        bot.request = AsyncMock(return_value={})
        with self.assertRaisesRegex(RuntimeError, 'file_info'):
            await bot.send_image('/v2/users/user/messages', 'https://example.org/a', 'm', ('C2C_MESSAGE_CREATE','user','m'), 1)
        with self.assertRaisesRegex(RuntimeError, '/gateway'):
            await bot.connection()

    async def test_rejected_ack_reply_is_attempted_once_even_if_send_fails(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.request = AsyncMock(side_effect=qqbot.QQError(403, 630004))
        bot.send = AsyncMock(side_effect=qqbot.QQError(403, 123))
        with patch('qqbot.migrated_search', return_value=[CARD]), \
             patch('qqbot.enrich_card', new=AsyncMock(return_value={**CARD, 'language': '英文'})), \
             self.assertLogs('riftref', level='WARNING') as logs:
            await bot.dispatch(interaction('rejected'))
        self.assertEqual(bot.send.await_count, 1)
        self.assertIn('stage=interaction-reply', '\n'.join(logs.output))
