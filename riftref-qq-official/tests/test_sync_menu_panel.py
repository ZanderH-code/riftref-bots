import asyncio
import contextlib
import copy
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('sync_menu_panel', ROOT / 'scripts/sync_menu_panel.py')
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def config():
    return json.loads((ROOT / 'deploy/panels.json').read_text(encoding='utf-8'))


class FakeBot:
    def __init__(self, pages=None):
        self.pages = pages or {}
        self.calls = []

    async def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if method == 'GET':
            params = kwargs['params']
            return self.pages.get((params['scope'], params.get('cursor', '')),
                                  {'records': [], 'next_cursor': '', 'is_end': True})
        return {}


def record(entry):
    return {'scope': entry['scope'], 'target_type': 'all', 'panel_id': 'private-id',
            'panel': copy.deepcopy(entry['panel'])}


class SyncTests(unittest.TestCase):
    def test_default_is_local_and_redacted(self):
        output = io.StringIO()
        with mock.patch.object(sync, 'apply', side_effect=AssertionError), \
                mock.patch('qqbot.load_credentials', side_effect=AssertionError), \
                mock.patch('socket.socket', side_effect=AssertionError), contextlib.redirect_stdout(output):
            self.assertEqual(sync.main([]), 0)
        self.assertIn('dry-run', output.getvalue())
        self.assertIn('覆盖', output.getvalue())
        plan = json.loads(output.getvalue()[output.getvalue().index('{'):])
        self.assertEqual(plan['menu']['json'], {'menu': config()['menu']})
        self.assertEqual(len(plan['panels']), 2)
        self.assertEqual(plan['panels'][0]['if_missing']['json']['target_type'], 'all')
        for forbidden in ('openid', 'token'):
            self.assertNotIn(forbidden, output.getvalue())

    def test_custom_description_is_redacted(self):
        data = config()
        data['panels'][0]['panel']['items'][0]['desc'] = 'token=secret'
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            path.write_text(json.dumps(data), encoding='utf-8')
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(sync.main(['--config', str(path)]), 0)
        self.assertNotIn('secret', output.getvalue())
        self.assertNotIn('token', output.getvalue())
        self.assertIn('[redacted]', output.getvalue())

    def test_strict_validation(self):
        for mutation in ('unknown', 'scope', 'type', 'length', 'commands', 'remark', 'panel_count', 'item_count', 'menu_count', 'menu_name'):
            data = config()
            if mutation == 'unknown': data['panels'][0]['user_openids'] = ['secret']
            if mutation == 'scope': data['panels'][0]['scope'] = 'c2c'
            if mutation == 'type': data['menu']['items'][0]['type'] = 'link'
            if mutation == 'length': data['panels'][0]['panel']['items'][0]['desc'] = '字' * 16
            if mutation == 'commands': data['menu']['items'][1]['send_message'] = '查卡'
            if mutation == 'remark': data['panels'][0]['panel']['remark'] = 'other-project'
            if mutation == 'panel_count': data['panels'].pop()
            if mutation == 'item_count': data['panels'][0]['panel']['items'].pop()
            if mutation == 'menu_count': data['menu']['items'].extend([data['menu']['items'][0]] * 5)
            if mutation == 'menu_name': data['menu']['items'][0]['name'] = '字' * 6
            with self.subTest(mutation=mutation), self.assertRaises(sync.SyncError):
                sync.validate(data)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'data.json'
            path.write_text('{"menu":{},"menu":{}}')
            with self.assertRaises(sync.SyncError): sync.load_config(path)

    def test_chinese_length_boundaries_and_language_usage(self):
        sync.text('字' * 5, 10)
        with self.assertRaises(sync.SyncError): sync.text('字' * 6, 10)
        sync.text('字' * 7, 14)
        with self.assertRaises(sync.SyncError): sync.text('字' * 8, 14)
        sync.text('字' * 15, 30)
        for entry in config()['panels']:
            for item in entry['panel']['items'][3:]:
                self.assertIn('查卡后2分钟', item['desc'])

    def test_apply_http_error_exposes_only_status_and_code(self):
        import qqbot
        response = mock.Mock(status=403)
        session = mock.MagicMock()
        session.__aenter__ = mock.AsyncMock(return_value=session)
        session.__aexit__ = mock.AsyncMock(return_value=False)

        async def fail_response(bot, data):
            await bot.response_data(response)

        error = qqbot.QQError(403, 40030008, message='secret response openid token')
        out, err = io.StringIO(), io.StringIO()
        with mock.patch('qqbot.load_credentials', return_value={'QQ_APP_ID': 'mock', 'QQ_CLIENT_SECRET': 'mock'}), \
                mock.patch('aiohttp.ClientSession', return_value=session), \
                mock.patch.object(qqbot.Bot, 'response_data', new=mock.AsyncMock(side_effect=error)), \
                mock.patch.object(sync, 'sync', side_effect=fail_response), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(sync.main(['--apply']), 1)
        self.assertEqual(err.getvalue().strip(), 'HTTP status=403 code=40030008')
        for value in ('secret', 'openid', 'token', 'response'):
            self.assertNotIn(value, out.getvalue() + err.getvalue())

    def test_creates_missing_and_replaces_menu(self):
        bot = FakeBot()
        asyncio.run(sync.sync(bot, config()))
        self.assertEqual([c[0] for c in bot.calls], ['GET', 'GET', 'POST', 'POST', 'PUT'])
        self.assertEqual(bot.calls[-1][1], '/v2/menu')
        self.assertEqual(bot.calls[-1][2]['json'], {'menu': config()['menu']})
        self.assertTrue(all(c[2]['retry_errors'] is False for c in bot.calls))
        bot.pages = {(entry['scope'], ''): {'records': [record(entry)], 'next_cursor': '', 'is_end': True}
                     for entry in config()['panels']}
        bot.calls.clear()
        asyncio.run(sync.sync(bot, config()))
        self.assertEqual([c[0] for c in bot.calls], ['GET', 'GET', 'PUT'])
        self.assertEqual(bot.calls[-1][1], '/v2/menu')

    def test_platform_write_failure_stops_remaining_writes(self):
        import qqbot
        for failure in ('POST', 'PUT'):
            bot = FakeBot()
            original_request = bot.request

            async def request(method, path, **kwargs):
                if method == failure:
                    raise qqbot.QQError(403, 40030008)
                return await original_request(method, path, **kwargs)

            bot.request = request
            with self.subTest(failure=failure), self.assertRaises(qqbot.QQError):
                asyncio.run(sync.sync(bot, config()))
            if failure == 'POST':
                self.assertTrue(all(c[0] == 'GET' for c in bot.calls))

    def test_pagination_existing_and_duplicate_refused_before_writes(self):
        data = config()
        group = record(data['panels'][0])
        pages = {('group', ''): {'records': [], 'next_cursor': 'next', 'is_end': False},
                 ('group', 'next'): {'records': [group], 'next_cursor': '', 'is_end': True},
                 ('c2c', ''): {'records': [record(data['panels'][1])], 'next_cursor': '', 'is_end': True}}
        bot = FakeBot(pages)
        asyncio.run(sync.sync(bot, data))
        self.assertEqual([c[0] for c in bot.calls], ['GET', 'GET', 'GET', 'PUT'])
        pages[('c2c', '')]['records'].append(record(data['panels'][1]))
        bot = FakeBot(pages)
        with self.assertRaises(sync.SyncError): asyncio.run(sync.sync(bot, data))
        self.assertTrue(all(c[0] == 'GET' for c in bot.calls))

    def test_changed_panel_updated_then_second_sync_is_idempotent(self):
        data = config()
        old = record(data['panels'][1])
        old['panel']['items'][0]['desc'] = 'different'
        pages = {(entry['scope'], ''): {'records': [record(entry)], 'next_cursor': '', 'is_end': True}
                 for entry in data['panels']}
        pages[('c2c', '')]['records'] = [old]
        bot = FakeBot(pages)
        asyncio.run(sync.sync(bot, data))
        self.assertEqual([c[:2] for c in bot.calls], [
            ('GET', '/v2/panels'), ('GET', '/v2/panels'),
            ('PUT', '/v2/panels/private-id'), ('PUT', '/v2/menu')])
        update = bot.calls[2][2]['json']
        self.assertEqual(update, {'panel': data['panels'][1]['panel']})
        old['panel'] = copy.deepcopy(update['panel'])
        bot.calls.clear()
        asyncio.run(sync.sync(bot, data))
        self.assertEqual([c[0] for c in bot.calls], ['GET', 'GET', 'PUT'])
        self.assertEqual(bot.calls[-1][1], '/v2/menu')

    def test_foreign_target_scope_or_invalid_id_stops_before_writes(self):
        for change in ('target', 'scope', 'id'):
            old = record(config()['panels'][1])
            if change == 'target': old['target_type'] = 'specific'
            if change == 'scope': old['scope'] = 'group'
            if change == 'id': old['panel_id'] = '../secret?token=secret'
            bot = FakeBot({('c2c', ''): {'records': [old], 'next_cursor': '', 'is_end': True}})
            with self.subTest(change=change), self.assertRaises(sync.SyncError):
                asyncio.run(sync.sync(bot, config()))
            self.assertTrue(all(c[0] == 'GET' for c in bot.calls))

    def test_foreign_remark_is_never_modified_or_deleted(self):
        foreign = record(config()['panels'][0])
        foreign['panel']['remark'] = 'other-project'
        bot = FakeBot({('group', ''): {'records': [foreign], 'next_cursor': '', 'is_end': True}})
        asyncio.run(sync.sync(bot, config()))
        self.assertEqual([c[0] for c in bot.calls], ['GET', 'GET', 'POST', 'POST', 'PUT'])
        self.assertFalse(any(c[1].endswith('private-id') or c[0] == 'DELETE' for c in bot.calls))

    def test_pagination_loop_and_redacted_failure(self):
        bot = FakeBot({('group', ''): {'records': [], 'next_cursor': 'x', 'is_end': False},
                       ('group', 'x'): {'records': [], 'next_cursor': 'x', 'is_end': False}})
        with self.assertRaises(sync.SyncError): asyncio.run(sync.sync(bot, config()))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sync, 'apply', side_effect=RuntimeError('secret openid response')), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(sync.main(['--apply']), 1)
        self.assertNotIn('secret', out.getvalue() + err.getvalue())
        self.assertNotIn('openid', out.getvalue() + err.getvalue())


if __name__ == '__main__':
    unittest.main()
