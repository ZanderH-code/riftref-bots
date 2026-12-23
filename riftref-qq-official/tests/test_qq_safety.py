import asyncio
import json
import os
import re
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
import qqbot
from tests.isolated_log import setUpModule  # noqa: F401


class CredentialTests(unittest.TestCase):
    def test_restricted_file_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fake.env'
            path.write_text('# mock only\nexport QQ_APP_ID="file id" # comment\nQQ_CLIENT_SECRET=\'dummy secret\'\n')
            path.chmod(0o600)
            values = qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(path), 'QQ_APP_ID': 'env-id'})
            self.assertEqual(values['QQ_APP_ID'], 'env-id')
            self.assertEqual(values['QQ_CLIENT_SECRET'], 'dummy secret')
            path.chmod(0o644)
            with self.assertRaises(ValueError):
                qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(path)})
            path.chmod(0o600)
            path.write_text('UNAPPROVED=dummy\n')
            with self.assertRaises(ValueError):
                qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(path)})
            path.write_text('QQ_APP_ID="$(touch /tmp/never-execute)"\n')
            self.assertEqual(qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(path)})['QQ_APP_ID'], '$(touch /tmp/never-execute)')
            link = Path(directory) / 'link'
            link.symlink_to(path)
            with self.assertRaises(ValueError):
                qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(link)})

    def test_model_config_is_separate_protected_and_transport_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'model.env'
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\nLLM_MODEL=local-model\n')
            path.chmod(0o600)
            values=qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path)})
            self.assertEqual(values['LLM_MODEL'],'local-model')
            self.assertEqual(values['LLM_BASE_URL'],'http://127.0.0.1:3425/v1')
            path.chmod(0o644)
            with self.assertRaises(ValueError): qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path)})
            path.chmod(0o600)
            link=Path(directory)/'link'; link.symlink_to(path)
            with self.assertRaises(ValueError): qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(link)})
            with self.assertRaises(ValueError):
                qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path),'LLM_BASE_URL':'http://example.org/v1'})
            with self.assertRaises(ValueError):
                qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path),'LLM_BASE_URL':'http://example.org/v1','LLM_API_KEY':'k'*24})
            self.assertEqual(qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path),'LLM_BASE_URL':'https://example.org/v1','LLM_API_KEY':'k'*24})['LLM_API_KEY'],'k'*24)

    def test_fallback_model_environment_overrides_model_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'model.env'
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\nLLM_MODEL=main-model\nLLM_FALLBACK_MODEL=file-fallback\n')
            path.chmod(0o600)
            values=qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path),
                                            'LLM_FALLBACK_MODEL':'auto/gpt-6-luna'})
            self.assertEqual(values['LLM_MODEL'],'main-model')
            self.assertEqual(values['LLM_FALLBACK_MODEL'],'auto/gpt-6-luna')
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\nLLM_MODEL=main-model\n')
            self.assertEqual(qqbot.load_model_config({'RIFTREF_MODEL_FILE':str(path),
                                                        'LLM_FALLBACK_MODEL':'auto/gpt-6-luna'})
                             ['LLM_FALLBACK_MODEL'], 'auto/gpt-6-luna')

    def test_explicit_empty_plural_fallback_suppresses_legacy_single_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'model.env'
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\n'
                            'LLM_MODEL=group/bot\n'
                            'LLM_FALLBACK_MODEL=file-fallback\n'
                            'LLM_FALLBACK_MODELS=file-one,file-two\n')
            path.chmod(0o600)
            values = qqbot.load_model_config({
                'RIFTREF_MODEL_FILE': str(path),
                'LLM_FALLBACK_MODELS': '',
            })
            self.assertEqual(values['LLM_FALLBACK_MODELS'], '')
            self.assertEqual(values['LLM_FALLBACK_MODEL'], 'file-fallback')
            self.assertEqual(qqbot.resolve_fallback_config(values), '')
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\n'
                            'LLM_MODEL=group/bot\n'
                            'LLM_FALLBACK_MODEL=file-fallback\n')
            values = qqbot.load_model_config({'RIFTREF_MODEL_FILE': str(path)})
            self.assertEqual(qqbot.resolve_fallback_config(values), 'file-fallback')

    def test_reasoning_effort_and_fallback_chain_environment_override_model_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'model.env'
            path.write_text('LLM_BASE_URL=http://127.0.0.1:3425/v1\nLLM_MODEL=main\n'
                            'LLM_FALLBACK_MODELS=file-one, file-two\n'
                            'LLM_REASONING_EFFORT=low\n'
                            'LLM_REASONING_EFFORT_POLICIES=\'{"reply":{"*":"medium"}}\'\n'
                            'LLM_MODEL_EFFORTS=\'{"vendor/model": ["low", "high"]}\'\n')
            path.chmod(0o600)
            values=qqbot.load_model_config({
                'RIFTREF_MODEL_FILE':str(path),
                'LLM_FALLBACK_MODELS':' auto/gpt-6-luna, deepseek/deepseek-flash ',
                'LLM_REASONING_EFFORT':'high'})
            self.assertEqual(values['LLM_FALLBACK_MODELS'],
                             ' auto/gpt-6-luna, deepseek/deepseek-flash ')
            self.assertEqual(values['LLM_REASONING_EFFORT'], 'high')
            self.assertEqual(json.loads(values['LLM_REASONING_EFFORT_POLICIES']),
                             {'reply': {'*': 'medium'}})
            self.assertEqual(json.loads(values['LLM_MODEL_EFFORTS']),
                             {'vendor/model': ['low', 'high']})

    def test_wrong_owner_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fake.env'
            path.write_text('QQ_APP_ID=mock\n')
            path.chmod(0o600)
            with patch('qqbot.os.getuid', return_value=os.getuid() + 1):
                with self.assertRaises(ValueError):
                    qqbot.load_credentials({'RIFTREF_CREDENTIALS_FILE': str(path)})

    def test_chunks_preserve_all_unicode(self):
        text = ('中文规则\nhttps://example.org/rules\n' * 300
                + '甲' * 900 + '。乙' * 900 + ' https://example.org/long/path?x=1。' + '丙' * 1000)
        chunks = qqbot.split_text(text)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(''.join(chunks), text)
        self.assertTrue(all(len(chunk.encode()) <= 1800 for chunk in chunks))
        urls = re.findall(r'https?://[^\s<>。！？；，、]+', text)
        chunk_urls = [url for chunk in chunks for url in re.findall(r'https?://[^\s<>。！？；，、]+', chunk)]
        self.assertEqual(chunk_urls, urls)
        self.assertTrue(all(url in chunk for url in urls for chunk in chunks if url in chunk))

    def test_state_contains_only_operational_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            bot = qqbot.Bot('dummy-app', 'dummy-secret', [], state_file=path)
            bot.status(connected=True)
            text = path.read_text()
            self.assertTrue(json.loads(text)['connected'])
            self.assertNotIn('dummy', text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(directory).iterdir()), [path])


class ExitCodeTests(unittest.TestCase):
    def test_fatal_and_retryable_exit_codes(self):
        credentials = {'QQ_APP_ID': 'mock', 'QQ_CLIENT_SECRET': 'mock'}
        for error, expected in ((qqbot.QQError(401, 1), 78), (qqbot.QQError(403, 2), 78),
                                (qqbot.QQError(429, 3), 1), (qqbot.QQError(500, 4), 1),
                                (qqbot.FatalGatewayError(), 78)):
            with self.subTest(error=error), patch('qqbot.load_credentials', return_value=credentials), \
                 patch('qqbot.load_sources', return_value=[]), patch('qqbot.load_model_config', return_value={}), \
                 patch('qqbot.asyncio.run', side_effect=error), \
                 patch('qqbot.Bot.run', new=lambda self: None), patch('qqbot.Bot.status'):
                with self.assertRaises(SystemExit) as caught:
                    qqbot.main([])
                self.assertEqual(caught.exception.code, expected)

    def test_invalid_and_missing_credentials_are_fatal(self):
        for result in (ValueError('bad permissions'), {}):
            with self.subTest(result=result), patch('qqbot.load_credentials') as loader, \
                 patch('qqbot.load_model_config', return_value={}):
                if isinstance(result, Exception): loader.side_effect = result
                else: loader.return_value = result
                with self.assertRaises(SystemExit) as caught:
                    qqbot.main([])
                self.assertEqual(caught.exception.code, 78)


class ReplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_url_rejection_falls_back_and_resumes_partial_reply(self):
        bot = qqbot.Bot('mock', 'mock', [])
        calls = []
        failed = False
        async def send(path, payload):
            nonlocal failed
            calls.append(payload.copy())
            if 'https://' in payload['content']:
                raise qqbot.QQError(400, 304023)
            if payload['msg_seq'] == 2 and not failed:
                failed = True
                raise qqbot.QQError(403, 999)
        bot.send = send
        text = 'https://example.org\n' + '中' * 1200
        with self.assertRaises(qqbot.QQError):
            await bot.send_reply('/mock', text, 'msg', 'key')
        self.assertIn('[链接已省略]', calls[1]['content'])
        await bot.send_reply('/mock', text, 'msg', 'key')
        self.assertEqual([call['msg_seq'] for call in calls], [1, 1, 2, 2, 3])

    async def test_long_reply_keeps_uncertainty_notice_as_final_chunk(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        sent = []
        async def send(path, payload): sent.append(payload.copy())
        bot.send = send
        text = '规则回答。' + ('很长的内容。' * 1800) + '\n\n' + qqbot.SEMANTIC_UNCERTAINTY_NOTICE
        with patch.object(bot.interactions, 'append'):
            await bot.send_reply('/mock', text, 'msg', ('GROUP_AT_MESSAGE_CREATE', 'g', 'm'))
        contents = [payload['content'] for payload in sent]
        self.assertLessEqual(len(contents), 5)
        self.assertTrue(contents[-1].endswith(qqbot.SEMANTIC_UNCERTAINTY_NOTICE))
        self.assertIn('已截断', '\n'.join(contents))

    async def test_inbound_platform_markup_is_removed_and_outbound_controls_are_stripped(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload): sent.append(payload.copy())
        bot.send=send
        with patch.object(bot.interactions,'append'):
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'markup','author':{'user_openid':'u'},
                'content':'<@!123>帮助<@456><faceType=3>'}})
            await bot.send_reply('/mock','安全\t\x00输出\x1f','outbound',('C2C_MESSAGE_CREATE','u','outbound'))
        self.assertIn('可用：查卡',sent[0]['markdown']['content'])
        self.assertNotRegex(sent[0]['markdown']['content'],r'<@!?|<faceType=')
        self.assertEqual(sent[1]['content'],'安全输出')

    async def test_content_safety_rejection_records_code_and_sends_brief_fallback(self):
        bot=qqbot.Bot('mock','mock',[],credentials={}); sent=[]
        async def send(path,payload):
            sent.append(payload.copy())
            if '私有摘录' in payload['content']:
                raise qqbot.QQError(400,304024)
        bot.send=send
        with patch('qqbot.Judge') as judge, patch.object(bot.interactions,'append'):
            judge.return_value.reply=AsyncMock(return_value='私有摘录不应泄露 https://riftref.org/private/source')
            await bot.dispatch({'t':'C2C_MESSAGE_CREATE','d':{'id':'unsafe','author':{'user_openid':'u'},'content':'规则问题'}})
        self.assertEqual(bot.state['last_error_code'],304024)
        self.assertEqual(len(sent),2)
        self.assertIn('暂时无法处理',sent[-1]['content'])
        self.assertNotIn('私有摘录',sent[-1]['content'])

    async def test_dispatch_logs_no_exception_secrets(self):
        bot = qqbot.Bot('mock', 'mock', [])
        bot.send = AsyncMock(side_effect=RuntimeError('dummy-sensitive-body https://dummy-secret/'))
        with self.assertLogs('riftref', level='WARNING') as logs:
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {'id': 'id', 'author': {'user_openid': 'u'}, 'content': '帮助'}})
        self.assertNotIn('dummy-sensitive-body', ''.join(logs.output))
        self.assertNotIn('dummy-secret', ''.join(logs.output))
        self.assertFalse(bot.seen)


class FatalErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_fatal_exits_and_retryable_backs_off(self):
        for status in (400, 401, 403):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'status.json'
                bot = qqbot.Bot('test-id', 'test-secret', [], state_file=path)
                async def fail():
                    bot.status(last_error_code=987)
                    raise qqbot.QQError(status, 987)
                bot.connection = fail
                bot.refresh_token_loop = AsyncMock()  # spins forever on a mocked sleep
                with patch('qqbot.asyncio.sleep', new_callable=AsyncMock) as sleep:
                    with self.assertRaises(qqbot.QQError):
                        await bot.run()
                    sleep.assert_not_awaited()
                self.assertEqual(json.loads(path.read_text())['last_error_code'], 987)
        bot = qqbot.Bot('test-id', 'test-secret', [])
        bot.connection = AsyncMock(side_effect=[qqbot.QQError(503, 42), qqbot.QQError(403, 43)])
        bot.refresh_token_loop = AsyncMock()
        with patch('qqbot.asyncio.sleep', new_callable=AsyncMock) as sleep:
            with self.assertRaises(qqbot.QQError):
                await bot.run()
            sleep.assert_awaited_once()
            self.assertGreaterEqual(sleep.await_args.args[0], 1)

    async def test_http_failure_records_platform_or_http_code(self):
        bot = qqbot.Bot('test-id', 'test-secret', [])
        for status, body, expected in ((400, {'code': 12345}, 12345), (401, {}, 401), (403, {'code': 44}, 44)):
            response = unittest.mock.Mock(status=status, headers={})
            response.json = AsyncMock(return_value=body)
            with self.assertRaises(qqbot.QQError):
                await bot.response_data(response)
            self.assertEqual(bot.state['last_error_code'], expected)
        bot.status(connected=True, ready_at='now')
        self.assertEqual(bot.state['last_error_code'], 44)

    async def test_gateway_fatal_close_and_ready_preserve_error(self):
        class Socket:
            close_code = 4914
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def receive_json(self, **kwargs): return {'op': 10, 'd': {'heartbeat_interval': 60000}}
            async def send_json(self, data): pass
            def __aiter__(self): return self
            async def __anext__(self):
                if getattr(self, 'sent', False): raise StopAsyncIteration
                self.sent = True
                class Message:
                    type = qqbot.aiohttp.WSMsgType.TEXT
                    def json(self): return {'op': 0, 't': 'READY', 'd': {'session_id': 'mock'}}
                return Message()
        class Session:
            def ws_connect(self, *args, **kwargs): return Socket()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'status.json'
            bot = qqbot.Bot('test-id', 'test-secret', [], state_file=path)
            bot.session = Session()
            bot.request = AsyncMock(return_value={'url': 'wss://example.invalid'})
            bot.access_token = AsyncMock(return_value='mock')
            bot.status(last_error_code=123)
            with self.assertRaises(qqbot.FatalGatewayError):
                await bot.connection()
            state = json.loads(path.read_text())
            self.assertTrue(state['ready_at'])
            self.assertEqual(state['last_error_code'], 4914)
            self.assertFalse(state['connected'])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class HttpSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.api_attempts = 0
        async def token(request):
            self.calls.append(('token', await request.json()))
            return web.json_response({'access_token': 'mock-token', 'expires_in': 7200})
        async def gateway(request):
            self.calls.append(('gateway', request.headers.get('Authorization')))
            self.api_attempts += 1
            if self.api_attempts == 1:
                return web.json_response({'code': 123, 'message': 'dummy-secret-body'}, status=429, headers={'Retry-After': '4'})
            return web.json_response({'url': 'wss://mock.invalid'})
        async def forbidden(request):
            return web.json_response({'code': 888, 'message': 'mock-secret Authorization: QQBot mock-token'}, status=403)
        app = web.Application()
        app.router.add_post('/app/getAppAccessToken', token)
        app.router.add_get('/gateway', gateway)
        app.router.add_get('/forbidden', forbidden)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        self.base = f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def test_check_uses_token_gateway_only_and_obeys_retry_after(self):
        bot = qqbot.Bot('mock-app', 'mock-secret', [], api=self.base)
        with patch('qqbot.AUTH_API', self.base), patch('qqbot.asyncio.sleep', new_callable=AsyncMock) as sleep:
            await bot.check()
        self.assertEqual([call[0] for call in self.calls], ['token', 'gateway', 'gateway'])
        self.assertEqual(self.calls[-1][1], 'QQBot mock-token')
        self.assertGreaterEqual(sleep.await_args.args[0], 4)
        self.assertTrue(bot.state['check_ok'])

    async def test_error_omits_body_and_http_metadata(self):
        bot = qqbot.Bot('mock-app', 'mock-secret', [], api=self.base)
        with patch('qqbot.AUTH_API', self.base):
            async with ClientSession() as bot.session:
                with self.assertRaises(qqbot.QQError) as caught:
                    await bot.request('GET', '/forbidden')
        self.assertEqual(str(caught.exception), 'QQ HTTP 403, code=888, message=QQ 接口返回错误')
        self.assertNotIn('mock-secret', repr(caught.exception))
        self.assertNotIn('mock-token', repr(caught.exception))

    async def test_token_lock_coalesces_refresh(self):
        bot = qqbot.Bot('mock-app', 'mock-secret', [], api=self.base)
        with patch('qqbot.AUTH_API', self.base):
            async with ClientSession() as bot.session:
                results = await asyncio.gather(*(bot.access_token() for _ in range(10)))
        self.assertEqual(results, ['mock-token'] * 10)
        self.assertEqual(len(self.calls), 1)
