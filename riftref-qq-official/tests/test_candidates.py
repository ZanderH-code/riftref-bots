import time
import unittest
from unittest.mock import AsyncMock, patch

import qqbot


RESULTS = [{'title': '候选卡牌名称很长的测试' + str(i), 'code': str(i),
            'text': '候选内容', 'source_url': 'https://example.org/' + str(i)} for i in range(1, 4)]


def event(msgid, text, member='member', group=True):
    data = {'id': msgid, 'content': text, 'author': {'member_openid': member} if group else {'user_openid': member}}
    if group:
        data['group_openid'] = 'group'
    return {'t': 'GROUP_AT_MESSAGE_CREATE' if group else 'C2C_MESSAGE_CREATE', 'd': data}


def payload_text(payload):
    return payload.get('content', payload.get('markdown', {}).get('content', ''))


class CandidateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = qqbot.Bot('mock', 'mock', [], credentials={})
        self.bot.send = AsyncMock()
        self.log = patch.object(self.bot.interactions, 'append')
        self.log.start()
        self.addCleanup(self.log.stop)

    async def test_card_and_search_buttons_and_selection(self):
        for command in ('查卡 不存在的名称', '搜索 关键词'):
            with self.subTest(command=command), patch('qqbot.migrated_search', return_value=RESULTS):
                await self.bot.dispatch(event(command, command))
                payload = self.bot.send.await_args.args[1]
                self.assertEqual(payload['msg_type'], 2)
                self.assertIn(RESULTS[0]['title'], payload['markdown']['content'])
                self.assertNotIn('回复编号', payload['markdown']['content'])
                self.assertNotIn('@我', payload['markdown']['content'])
                buttons = [b for row in payload['keyboard']['content']['rows'] for b in row['buttons']]
                self.assertEqual([b['action']['data'] for b in buttons], ['1', '2', '3'])
                self.assertTrue(all(b['action']['type'] == 2 and not b['action']['enter'] for b in buttons))
                self.assertTrue(all(len(b['render_data']['label']) <= 10 for b in buttons))
                self.assertNotIn('member', str(payload['keyboard']))
                await self.bot.dispatch(event(command + ' selected', '2'))
                self.assertIn(RESULTS[1]['title'], payload_text(self.bot.send.await_args.args[1]))

    async def test_question_and_followup_confirmation(self):
        group = {'name': '名字', 'results': RESULTS}
        with patch('qqbot.migrated_ambiguous_card_groups', side_effect=[[group], [group], []]), \
             patch('qqbot.Judge') as judge:
            judge.return_value.reply = AsyncMock(return_value='回答')
            await self.bot.dispatch(event('q', '卡牌怎么结算', group=False))
            button = self.bot.send.await_args.args[1]['keyboard']['content']['rows'][0]['buttons'][0]
            self.assertTrue(button['action']['enter'])
            await self.bot.dispatch(event('first', '1', group=False))
            self.assertIn('keyboard', self.bot.send.await_args.args[1])
            await self.bot.dispatch(event('second', '2', group=False))
            self.assertIn('已确认卡牌：' + RESULTS[1]['title'], judge.return_value.reply.await_args.args[0])

    async def test_failure_preserves_full_prompt_and_budget(self):
        self.bot.send.side_effect = [qqbot.QQError(400, 1), None]
        with patch('qqbot.migrated_search', return_value=RESULTS):
            await self.bot.dispatch(event('fail', '搜索 关键词', group=False))
        payloads = [call.args[1] for call in self.bot.send.await_args_list]
        self.assertEqual([p['msg_seq'] for p in payloads], [1, 2])
        self.assertIn('1. ' + RESULTS[0]['title'], payloads[1]['content'])
        self.assertIn('回复编号', payloads[1]['content'])
        self.assertLessEqual(max(p['msg_seq'] for p in payloads), 4)

    async def test_member_isolation_and_expiry(self):
        with patch('qqbot.migrated_search', return_value=RESULTS):
            await self.bot.dispatch(event('create', '查卡 不存在的名称'))
        await self.bot.dispatch(event('other', '1', member='other'))
        self.assertIn('没有待选择', payload_text(self.bot.send.await_args.args[1]))
        self.assertIn(('group', 'member'), self.bot.pending)
        self.bot.pending[('group', 'member')]['expires'] = time.monotonic() - 1
        await self.bot.dispatch(event('expired', '1'))
        self.assertIn('已过期', payload_text(self.bot.send.await_args.args[1]))

    async def test_all_flows_in_both_scenes_succeed_and_fallback(self):
        for flow in ('card', 'search', 'question'):
            for group in (False, True):
                for reject in (False, True):
                    bot = qqbot.Bot('mock', 'mock', [], credentials={})
                    bot.send = AsyncMock(side_effect=[qqbot.QQError(400, 1), None] if reject else None)
                    group_data = {'name': '简称', 'results': RESULTS}
                    text = {'card': '查卡 不存在的名称', 'search': '搜索 关键词', 'question': '这个简称怎么结算'}[flow]
                    with self.subTest(flow=flow, group=group, reject=reject), \
                            patch.object(bot.interactions, 'append'), \
                            patch('qqbot.migrated_search', return_value=RESULTS), \
                            patch('qqbot.migrated_ambiguous_card_groups', return_value=[group_data]):
                        await bot.dispatch(event('x', text, member='private-member', group=group))
                        sent = [call.args[1] for call in bot.send.await_args_list]
                        self.assertEqual([p['msg_seq'] for p in sent], [1, 2] if reject else [1])
                        self.assertIn('keyboard', sent[0])
                        self.assertNotIn('回复编号', sent[0]['markdown']['content'])
                        self.assertNotIn('@我', sent[0]['markdown']['content'])
                        self.assertEqual('点按钮后确认 @机器人并发送' in sent[0]['markdown']['content'], group)
                        self.assertIn(RESULTS[0]['title'], sent[0]['markdown']['content'])
                        self.assertNotIn('private-member', str(sent[0]['keyboard']))
                        if reject:
                            self.assertNotIn('keyboard', sent[1])
                            self.assertIn('回复编号', sent[1]['content'])
                            self.assertEqual('@我' in sent[1]['content'] or '@机器人' in sent[1]['content'], group)
                        self.assertLessEqual(sent[-1]['msg_seq'], 5 if group else 4)

    async def test_cached_keyboard_uses_manual_prompt(self):
        self.bot.keyboard_unavailable_until['group'] = time.monotonic() + 60
        with patch('qqbot.migrated_search', return_value=RESULTS):
            await self.bot.dispatch(event('cached', '查卡 不存在的名称'))
        payload = self.bot.send.await_args.args[1]
        self.assertNotIn('keyboard', payload)
        self.assertIn('回复编号', payload['content'])
        self.assertIn('@我', payload['content'])
        self.assertEqual(payload['msg_seq'], 1)

    def test_keyboard_limits(self):
        keyboard = qqbot.candidate_keyboard(RESULTS * 12, 'c2c')
        rows = keyboard['content']['rows']
        self.assertLessEqual(len(rows), 5)
        self.assertTrue(all(len(row['buttons']) <= 5 for row in rows))
        # Everything past the first page is reached through the paging row.
        self.assertEqual(rows[-1]['buttons'][-1]['action']['data'], '翻页 2')
