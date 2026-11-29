import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import notify_store
import qqbot


TOKEN = 'k' * 48
BIND = 'b' * 24


def event(content, msgid, openid='user'):
    return {'t': 'C2C_MESSAGE_CREATE', 'd': {
        'id': msgid, 'author': {'user_openid': openid}, 'content': content}}


def group_event(content, msgid):
    return {'t': 'GROUP_AT_MESSAGE_CREATE', 'd': {
        'id': msgid, 'group_openid': 'group',
        'author': {'member_openid': 'member'}, 'content': content}}


class NotifyBotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.config_path = base / 'notify.env'
        self.state_path = base / 'state'
        self.environment = patch.dict(os.environ, {
            'RIFTREF_NOTIFY_CONFIG': str(self.config_path),
            'RIFTREF_NOTIFY_STATE_DIR': str(self.state_path),
        })
        self.environment.start()
        notify_store.write_config({
            'token': TOKEN, 'openid': '', 'bind_code': BIND,
            'port': 8765, 'enabled': True}, self.config_path)
        self.bot = qqbot.Bot('mock', 'mock', [], credentials={})
        self.bot.send = AsyncMock()
        self.bot.interactions.append = Mock()

    async def asyncTearDown(self):
        self.environment.stop()
        self.temporary.cleanup()

    def payloads(self):
        return [call.args[1] for call in self.bot.send.await_args_list]

    def store(self):
        return notify_store.NotifyStore(self.state_path)

    async def test_binding_consumes_code_and_redacts_from_interaction_log(self):
        await self.bot.dispatch(event('/通知绑定 ' + BIND, 'bind-1'))
        config = notify_store.load_config(self.config_path)
        self.assertEqual(config['openid'], 'user')
        self.assertEqual(config['bind_code'], '')
        payload = self.payloads()[0]
        self.assertIn('通知绑定成功', payload['content'])
        self.assertEqual(payload['msg_seq'], 1)
        records = [call.args[0] for call in self.bot.interactions.append.call_args_list]
        self.assertEqual(records[0]['original_text'], '[通知绑定命令]')
        serialized = json.dumps(records, ensure_ascii=False)
        self.assertNotIn(BIND, serialized)
        self.assertNotIn(TOKEN, serialized)

    async def test_wrong_binding_group_and_already_bound(self):
        await self.bot.dispatch(event('/通知绑定 wrong-code', 'bind-wrong'))
        self.assertEqual(notify_store.load_config(self.config_path)['openid'], '')
        self.assertIn('无效', self.payloads()[0]['content'])
        await self.bot.dispatch(event('/通知绑定 ' + BIND, 'bind-1'))
        await self.bot.dispatch(event('/通知绑定 ' + BIND, 'bind-2'))
        self.assertIn('已绑定', self.payloads()[-1]['content'])
        await self.bot.dispatch(group_event('/通知绑定 ' + BIND, 'bind-group'))
        self.assertIn('仅支持私聊', self.payloads()[-1]['content'])

    async def test_slash_notify_flushes_three_and_acknowledges(self):
        notify_store.bind_openid('user', self.config_path)
        store = self.store()
        for index in range(4):
            store.enqueue({'title': f'更新{index}', 'body': f'内容{index}',
                           'key': f'k{index}'})
        await self.bot.dispatch(event('/通知', 'notify-1'))
        payloads = self.payloads()
        self.assertEqual([payload['msg_seq'] for payload in payloads], [1, 2, 3, 4])
        self.assertTrue(all('RiftRef 网站通知' in payload['content']
                            for payload in payloads[:3]))
        self.assertIn('还有 1 条待补发', payloads[3]['content'])
        self.assertEqual(store.count(), 1)
        before = len(self.payloads())
        await self.bot.dispatch(event('/通知', 'notify-2'))
        self.assertIn('内容3', self.payloads()[-1]['content'])
        self.assertEqual(len(self.payloads()), before + 1)
        self.assertEqual(store.count(), 0)
        await self.bot.dispatch(event('/通知', 'notify-3'))
        self.assertIn('暂无排队通知', self.payloads()[-1]['content'])

    async def test_regular_c2c_preflush_one_and_only_for_bound_openid(self):
        notify_store.bind_openid('user', self.config_path)
        store = self.store()
        store.enqueue({'body': '排队一', 'key': 'one'})
        store.enqueue({'body': '排队二', 'key': 'two'})
        await self.bot.dispatch(event('眩晕单位可以移动吗', 'question-1'))
        payloads = self.payloads()
        self.assertGreaterEqual(len(payloads), 2)
        self.assertEqual(payloads[0]['msg_seq'], 1)
        self.assertIn('排队一', payloads[0]['content'])
        self.assertEqual(payloads[1]['msg_seq'], 2)
        self.assertNotIn('排队二', payloads[0]['content'])
        self.assertEqual(store.count(), 1)

        other = qqbot.Bot('mock', 'mock', [], credentials={})
        other.send = AsyncMock()
        other.interactions.append = Mock()
        await other.dispatch(event('/通知', 'other-1', openid='other-user'))
        self.assertIn('未绑定', other.send.await_args_list[0].args[1]['content'])
        self.assertEqual(store.count(), 1)

    async def test_command_messages_do_not_preflush(self):
        notify_store.bind_openid('user', self.config_path)
        store = self.store()
        store.enqueue({'body': '排队', 'key': 'queued'})
        for index, content in enumerate(
                ('查卡 测试', '搜索 424.1', '帮助', '/其他命令')):
            with self.subTest(content=content):
                await self.bot.dispatch(event(content, f'command-{index}'))
                self.assertEqual(store.count(), 1)
        serialized = json.dumps(self.payloads(), ensure_ascii=False)
        self.assertNotIn('【RiftRef 网站通知】', serialized)

    async def test_notification_failure_does_not_break_normal_reply(self):
        notify_store.bind_openid('user', self.config_path)
        self.store().enqueue({'body': '排队', 'key': 'queued'})
        with patch('qqbot.notify_sender.flush_passive',
                   new=AsyncMock(side_effect=RuntimeError('boom'))):
            await self.bot.dispatch(event('眩晕单位可以移动吗', 'question-2'))
        self.assertTrue(any(payload.get('msg_type') == 2 or payload.get('content')
                            for payload in self.payloads()))

    async def test_malformed_config_is_ignored_for_normal_messages(self):
        self.config_path.chmod(0o644)
        await self.bot.dispatch(event('眩晕单位可以移动吗', 'question-3'))
        self.assertTrue(self.payloads())
        self.assertTrue(self.bot.notify_warning_logged)


if __name__ == '__main__':
    unittest.main()
