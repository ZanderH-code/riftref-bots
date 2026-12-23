import asyncio
import unittest
from aiohttp import web, ClientSession
import qqbot
from tests.isolated_log import setUpModule  # noqa: F401


class GatewayIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_token_gateway_identify_event_and_reply(self):
        received = {}
        done = asyncio.Event()
        async def token(request):
            received['credentials'] = await request.json()
            return web.json_response({'access_token': 'token', 'expires_in': '7200'})
        async def gateway(request):
            received['auth'] = request.headers.get('Authorization')
            return web.json_response({'url': base.replace('http:', 'ws:') + '/ws'})
        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json({'op': 10, 'd': {'heartbeat_interval': 60000}})
            received['identify'] = await ws.receive_json()
            await ws.send_json({'op': 0, 's': 1, 't': 'READY', 'd': {'session_id': 'session'}})
            await ws.send_json({'op': 0, 's': 2, 't': 'GROUP_AT_MESSAGE_CREATE', 'd': {'id': 'm1', 'group_openid': 'g1', 'content': '禁止'}})
            await asyncio.wait_for(done.wait(), 3)
            await ws.close()
            return ws
        async def reply(request):
            received['reply_auth'] = request.headers.get('Authorization')
            received.setdefault('replies', []).append(await request.json())
            received['reply'] = received['replies'][-1]
            done.set()
            return web.json_response({'id': 'reply'})
        app = web.Application()
        app.router.add_post('/app/getAppAccessToken', token)
        app.router.add_get('/gateway', gateway)
        app.router.add_get('/ws', websocket)
        app.router.add_post('/v2/groups/g1/messages', reply)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        previous, previous_auth = qqbot.API, qqbot.AUTH_API
        qqbot.API = base
        qqbot.AUTH_API = base
        try:
            async with ClientSession() as session:
                bot = qqbot.Bot('appid', 'secret', [{'title':'禁止', 'text':'规则文本', 'keywords':['禁止'], 'version':'v1', 'url':'https://riftref.org/rules'}])
                bot.session = session
                await bot.connection()
                self.assertIsNotNone(bot.state['ready_at'])
                self.assertIsNotNone(bot.state['last_event_at'])
                self.assertFalse(bot.state['connected'])
                if bot.tasks: await asyncio.gather(*bot.tasks)
            self.assertEqual(received['credentials'], {'appId':'appid', 'clientSecret':'secret'})
            self.assertEqual(received['auth'], 'QQBot token')
            self.assertEqual(received['identify']['d']['intents'], (1 << 25) | (1 << 26))
            self.assertEqual(received['reply_auth'], 'QQBot token')
            self.assertEqual(received['reply']['msg_id'], 'm1')
            rendered='\n'.join(reply.get('content',reply.get('markdown',{}).get('content',''))
                                for reply in received['replies'])
            self.assertIn('规则文本', rendered)
            self.assertIn('[来源](https://riftref.org/rules)', rendered)
        finally:
            qqbot.API = previous
            qqbot.AUTH_API = previous_auth
            await runner.cleanup()
