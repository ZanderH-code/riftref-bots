import time
import unittest
from unittest.mock import patch
from unittest import mock

import qqbot


def event(mid, text, member='u', group=False):
    data = {'id': mid, 'content': text,
            'author': {'member_openid': member} if group else {'user_openid': member}}
    if group:
        data['group_openid'] = 'g'
    return {'t': 'GROUP_AT_MESSAGE_CREATE' if group else 'C2C_MESSAGE_CREATE', 'd': data}


def text(payload):
    return payload.get('content', payload.get('markdown', {}).get('content', ''))


class CardMentionFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = qqbot.Bot('mock', 'mock', [], credentials={})
        self.bot.send = mock.AsyncMock()
        self.log = patch.object(self.bot.interactions, 'append')
        self.log.start()
        self.addCleanup(self.log.stop)

    async def test_multiple_ambiguities_are_confirmed_before_judge(self):
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = mock.AsyncMock(return_value='已核对。')
            await self.bot.dispatch(event('q', '派克和螳螂的技能如何结算？'))
            judge.assert_not_called()
            self.assertIn(('u',), self.bot.pending)
            first = self.bot.pending[('u',)]['results'][0]
            buttons = [button for row in self.bot.send.await_args.args[1]['keyboard']['content']['rows']
                       for button in row['buttons']]
            self.assertNotIn('0', [button['action']['data'] for button in buttons])
            await self.bot.dispatch(event('a', '1'))
            judge.assert_not_called()
            second = self.bot.pending[('u',)]['results'][0]
            await self.bot.dispatch(event('b', '1'))
            prompt = judge.return_value.reply.await_args.args[0]
            for card in (first, second):
                self.assertIn('已确认卡牌：' + card['title'] + '（' + card['code'] + '）', prompt)

    async def test_unique_colored_nickname_is_confirmed_without_extra_button(self):
        question = ('A玩家7战力单位进攻B玩家控制的有一个迅捷蟹的祖安地沟，'
                    'B玩家有一个远见面具，A玩家征服成功触发祖安地沟时，'
                    'B玩家响应打出橙狮子狗到战场，最后橙狮子狗是多少战力？')
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = mock.AsyncMock(return_value='已核对。')
            await self.bot.dispatch(event('unique-rengar', question))
            judge.return_value.reply.assert_awaited_once()
            self.assertNotIn(('u',), self.bot.pending)
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertIn('已确认卡牌：雷恩加尔 异兽猎手（UNL-120/219）', prompt)
            payloads = [call.args[1] for call in self.bot.send.await_args_list]
            self.assertFalse(any(payload.get('keyboard') for payload in payloads))

    async def test_strong_unknown_without_candidates_is_confirmed_before_judge(self):
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='缺少卡牌资料。')
            await self.bot.dispatch(event('q', '【龘靐齉爩】的效果是什么？'))
            judge.assert_not_called()
            pending = self.bot.pending[('u',)]
            self.assertEqual(pending['results'], [])
            self.assertTrue(pending['allow_zero'])
            payload = self.bot.send.await_args.args[1]
            self.assertIn('完整卡名或卡号', text(payload))
            self.assertIn('0\\. 这不是卡牌', text(payload))
            await self.bot.dispatch(event('continue-as-text', '0'))
            judge.return_value.reply.assert_awaited_once()
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertNotIn('未核实名称：', prompt)
            self.assertNotIn('已确认卡牌：龘靐齉爩', prompt)

    async def test_context_is_scoped_to_member_and_expires(self):
        card = {'kind': 'Card', 'title': '星界灵鹭', 'code': 'VEN-044/166'}
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = mock.AsyncMock(return_value='已核对。')
            self.bot.card_history[('GROUP_AT_MESSAGE_CREATE', 'g', 'a')] = {'card': card, 'expires': time.monotonic()+120}
            await self.bot.dispatch(event('a1', '它的效果怎么触发？', 'a', True))
            self.assertIn('已确认卡牌：星界灵鹭（VEN-044/166）', judge.return_value.reply.await_args.args[0])
            judge.reset_mock()
            await self.bot.dispatch(event('b1', '这张卡的效果怎么触发？', 'b', True))
            judge.assert_not_called()
            self.assertIn('请提供', text(self.bot.send.await_args.args[1]))
            self.bot.card_history[('GROUP_AT_MESSAGE_CREATE', 'g', 'a')]['expires'] = 0
            await self.bot.dispatch(event('a2', '这张卡的效果怎么触发？', 'a', True))
            judge.assert_not_called()

    async def test_reported_rule_questions_reach_judge(self):
        questions = ('眩晕的单位，它还能移动吗？', '它是什么',
                     '对手使用了反应牌，我能回应吗', '敌方的英雄在战场上，我能打出装备吗',
                     '我方的据点被占领了怎么办', '眩晕的单位能移动吗', '法术对决阶段是什么',
                     '424.1', '经验是什么意思', '如何计算得分', '待命的牌被翻开时能否响应')
        for index, question in enumerate(questions):
            with self.subTest(question=question), patch('qqbot.Judge') as judge:
                judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
                await self.bot.dispatch(event(f'rule-{index}', question))
                judge.return_value.reply.assert_awaited_once()
                self.assertNotIn(('u',), self.bot.pending)

    async def test_pronouns_without_history_do_not_create_pending(self):
        for index, pronoun in enumerate(('它', '这张', '那张', '这张卡', '那张卡', '该卡', '刚才那张')):
            with self.subTest(pronoun=pronoun), patch('qqbot.Judge') as judge:
                judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
                await self.bot.dispatch(event(f'pronoun-{index}', pronoun + '是什么'))
                if pronoun in ('它', '这张', '那张'):
                    judge.return_value.reply.assert_awaited_once()
                else:
                    judge.assert_not_called()
                    self.assertIn('完整卡名或卡号', text(self.bot.send.await_args.args[1]))
                self.assertNotIn(('u',), self.bot.pending)

    async def test_zero_choice_survives_another_confirmation(self):
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
            await self.bot.dispatch(event('mixed', '灵鹫的效果与派克的技能如何结算？', group=True))
            key = ('g', 'u')
            # Known ambiguity is asked first; possible typos wait for the model pass.
            self.assertEqual(self.bot.pending[key]['group_name'], '派克')
            self.assertFalse(self.bot.pending[key]['allow_zero'])
            buttons = [b for row in self.bot.send.await_args.args[1]['keyboard']['content']['rows']
                       for b in row['buttons']]
            self.assertNotIn('0', [b['action']['data'] for b in buttons])
            await self.bot.dispatch(event('choose-card', '1', group=True))
            judge.return_value.reply.assert_not_awaited()
            self.assertEqual(self.bot.pending[key]['group_name'], '灵鹫')
            await self.bot.dispatch(event('skip-typo', '0', group=True))
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertNotIn('未核实名称：灵鹫', prompt)
            self.assertIn('已确认卡牌：派克', prompt)
            self.assertNotIn(key, self.bot.pending)

    async def test_explicit_unknown_card_lookup_asks_for_name(self):
        with patch('qqbot.Judge') as judge:
            await self.bot.dispatch(event('explicit', '查一下荒芜神秘火龙这张卡'))
            judge.assert_not_called()
            self.assertIn('请提供', text(self.bot.send.await_args.args[1]))
            self.assertNotIn(('u',), self.bot.pending)

    async def test_unknown_choice_zero_continues_safely(self):
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
            await self.bot.dispatch(event('q0', '灵鹫的效果如何？'))
            self.assertIn(('u',), self.bot.pending)
            payload = self.bot.send.await_args.args[1]
            self.assertIn('0\\. 这不是卡牌', text(payload))
            buttons = [b for row in payload['keyboard']['content']['rows'] for b in row['buttons']]
            self.assertIn('0', [b['action']['data'] for b in buttons])
            await self.bot.dispatch(event('a0', '0'))
            judge.return_value.reply.assert_awaited_once()
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertNotIn('未核实名称：灵鹫', prompt)
            self.assertNotIn('未核实名称：', prompt)
            self.assertNotIn(('u',), self.bot.pending)

    async def test_21c_typos_confirm_best_card_candidate(self):
        cases = (('灵鹫的效果如何', '星界灵鹭'), ('魔滕的效果是什么', '魔腾 惊魂夜'))
        for index, (question, expected) in enumerate(cases):
            with self.subTest(question=question), patch('qqbot.Judge') as judge:
                judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
                await self.bot.dispatch(event(f'21c-{index}', question))
                pending = self.bot.pending[('u',)]
                self.assertEqual(pending['results'][0]['title'], expected)
                await self.bot.dispatch(event(f'21c-answer-{index}', '1'))
                judge.return_value.reply.assert_awaited_once()
                self.assertNotIn(('u',), self.bot.pending)

    async def test_bird_and_typo_are_asked_once_before_judging(self):
        cases = (
            ('我方大鸟在战场，大鸟的减费效果，是否在魔腾打出后适用？', '大鸟'),
            ('我方回合第一张卡使用增援，将灵鹫打入自己控制的战场，能否启动灵鹫的效果', '灵鹫'),
        )
        for index, (question, mention) in enumerate(cases):
            with self.subTest(mention=mention), patch('qqbot.Judge') as judge:
                judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
                await self.bot.dispatch(event(f'case-{index}', question))
                pending = self.bot.pending[('u',)]
                self.assertEqual(pending['group_name'], mention)
                selected = next(i for i, card in enumerate(pending['results'], 1)
                                if card['title'] == '星界灵鹭')
                await self.bot.dispatch(event(f'answer-{index}', str(selected)))
                judge.return_value.reply.assert_awaited_once()
                self.assertNotIn(('u',), self.bot.pending)
                self.assertIn('已确认卡牌：星界灵鹭', judge.return_value.reply.await_args.args[0])

    async def test_mixed_four_mentions_zero_choice_confirms_everything_before_single_judge(self):
        question = '回音击、派克和【龘靐齉爩】如何结算，我方打出灵鹫'
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='已核对。')
            await self.bot.dispatch(event('mixed-four', question))
            key = ('u',)
            self.assertEqual(self.bot.pending[key]['group_name'], '派克')
            judge.assert_not_called()
            await self.bot.dispatch(event('mixed-four-choose-pyke', '1'))
            self.assertEqual(self.bot.pending[key]['group_name'], '龘靐齉爩')
            judge.assert_not_called()
            await self.bot.dispatch(event('mixed-four-zero', '0'))
            self.assertEqual(self.bot.pending[key]['group_name'], '灵鹫')
            judge.assert_not_called()
            selected = next(i for i, card in enumerate(self.bot.pending[key]['results'], 1)
                            if card['title'] == '星界灵鹭')
            await self.bot.dispatch(event('mixed-four-choose-heron', str(selected)))
            judge.return_value.reply.assert_awaited_once()
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertIn('已确认卡牌：回音击（VEN-034/166）', prompt)
            self.assertIn('已确认卡牌：派克 码头屠夫', prompt)
            self.assertIn('已确认卡牌：星界灵鹭', prompt)
            self.assertNotIn('已确认卡牌：龘靐齉爩', prompt)
            self.assertNotIn('未核实名称：', prompt)
            self.assertNotIn(key, self.bot.pending)

    async def test_timeout_partial_name_requires_confirmation_and_incomplete_answer_warns(self):
        self.bot.credentials = {'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'}
        self.bot.session = object()
        with (patch('qqbot.Judge') as judge, patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = mock.AsyncMock(side_effect=TimeoutError)
            judge.return_value.classify_question = mock.AsyncMock(return_value=True)
            judge.return_value.reply = mock.AsyncMock(return_value='规则回答。')
            await self.bot.dispatch(event('21h-short', '打出增援后可以移动灵鹭吗？'))
            self.assertEqual(self.bot.pending[('u',)]['group_name'], '灵鹭')
            judge.return_value.reply.assert_not_called()
            await self.bot.dispatch(event('21h-select', '1'))
            judge.return_value.reply.assert_awaited_once()
            self.assertIn('若问题还涉及其他卡牌', '\n'.join(text(call.args[1]) for call in self.bot.send.await_args_list))
            self.bot.send.reset_mock()
            judge.return_value.reply.reset_mock()
            judge.return_value.reply.return_value = qqbot.CitationAnswer(
                '依据[1]。' + '很长的规则说明。' * 1800,
                ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/zh/rules/test'},))
            await self.bot.dispatch(event('21h-unseen', '增援与玄穹密使如何结算？'))
            judge.return_value.reply.assert_awaited_once()
            self.assertIn('若问题还涉及其他卡牌', '\n'.join(text(call.args[1]) for call in self.bot.send.await_args_list))
            self.bot.send.reset_mock()
            await self.bot.dispatch(event('21h-rule', '眩晕的单位能移动吗'))
            self.assertNotIn('若问题还涉及其他卡牌', '\n'.join(text(call.args[1]) for call in self.bot.send.await_args_list))

    async def test_finish_card_resolution_summary_contains_only_counts_and_codes(self):
        append = mock.Mock()
        self.bot.interactions.append = append
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='已核对。')
            await self.bot.dispatch(event(
                'summary', '待命状态的回音击能否选择另一个战场，以此发动效果'))
        finish = next(call.args[0] for call in append.call_args_list
                      if call.args[0].get('event') == 'finish')
        summary = finish['card_resolution']
        self.assertEqual(summary['codes'], ['VEN-034/166'])
        self.assertEqual(set(summary), {'counts', 'codes'})
        self.assertNotIn('另一个战场', repr(summary))
        self.assertNotIn('mention', repr(summary))

    async def test_color_aliases_go_to_judge_with_confirmed_codes(self):
        with patch('qqbot.Judge') as judge:
            judge.return_value.reply = mock.AsyncMock(return_value='已核对。')
            await self.bot.dispatch(event('q', '紫派克与紫螳螂有什么效果？'))
            prompt = judge.return_value.reply.await_args.args[0]
            self.assertIn('已确认卡牌：派克 深渊再临（UNL-145/219）', prompt)
            self.assertIn('已确认卡牌：卡兹克 恐怖畸变（UNL-143/219）', prompt)
            combined = '\n'.join(text(call.args[1]) for call in self.bot.send.await_args_list)
            self.assertIn('紫派克', combined)
            self.assertIn('派克 深渊再临', combined)


if __name__ == '__main__':
    unittest.main()
