"""Regression corpus for ordinary rules questions that must reach the Judge."""
import unittest
from unittest import mock

import qqbot
from card_mentions import resolve_mentions


RULE_QUESTIONS = (
    '使用了法术之后可以撤回吗',
    '打出了法术之后对手能响应吗',
    '我使用了技能之后还能移动吗',
    '使用法术之前能改变目标吗',
    '打出装备以前能查看手牌吗',
    '发动技能以后可以再响应吗',
    '使用反应牌之时可以支付费用吗',
    '打出法术的时候能否改变目标',
    '战斗期间可以使用法术吗',
    '回合之中能否移动单位',
    '准备阶段之后可以打出装备吗',
    '结束阶段之前还能使用技能吗',
    '法术结算之后是否进入弃牌堆',
    '技能生效之前能否改变目标',
    '战斗开始的时候可以发动技能吗',
    '打出一张法术牌之后能否撤回',
    '对手使用了反应牌之后我能回应吗',
    '被眩晕的单位可以移动吗',
    '单位被消灭之后装备会去哪里',
    '单位被召回之前能否发动技能',
    '据点被占领以后如何计算得分',
    '手牌被弃掉的时候能否响应',
    '牌库被洗牌之前能查看牌顶吗',
    '战场被争夺期间可以移动吗',
    '让单位移动到战场后是否能攻击',
    '让一个眩晕单位移动可以吗',
    '让英雄休眠之后还能防御吗',
    '把装备放入弃牌堆之前可以响应吗',
    '把手牌放入牌库之后能否洗牌',
    '把单位移动到战场的时候能否响应',
    '将装备放入手牌之后可以打出吗',
    '将单位移出战场以前是否会触发技能',
    '将法术放入弃牌堆之后还能使用吗',
    '能否在回合开始之前支付费用',
    '是否可以在战斗期间打出反应牌',
    '可以在对手回合使用技能吗',
    '待命的牌被翻开时能否响应',
    '经验是什么意思',
    '如何计算得分',
    '法术对决阶段是什么',
    '眩晕的单位能移动吗',
    '我方的据点被占领了怎么办',
    '敌方的英雄在战场上，我能打出装备吗',
    '对手使用了反应牌，我能回应吗',
    '法术使用以后可以改变目标吗',
    '我方使用技能之前对方可以响应吗',
    '法术结算之中能改变目标吗',
    '我方的单位在战场期间是否能防御',
    '使用技能之时，对手可以打出反应牌吗',
    '打出装备的时候需要支付多少费用',
    '我方腾出一个位置后能否再打出单位',
    '我方先手打出两张卡后能否再出',
    '敌方后手可以在阶段开始时打出三张卡吗',
    '对方回合结束后能否再打出单位',
    '我方单位移动后再翻开两张牌是否可行',
    '敌方打出一张法术后我还能响应吗',
    '对方的单位被移出战场后会触发什么',
    '我方的单位在场时可以再打出一件装备吗',
    '敌方英雄在战场上能否被眩晕',
    '对方卡牌被弃掉后能否响应',
    '先手玩家在战斗开始阶段打出两张卡后，对手能响应吗',
    '后手玩家在第二阶段后可以再出牌吗',
    '回合结束后我方还能移动单位吗',
    '第一阶段开始前能否打出卡牌',
    '我方控制两个战场后可以出多少张卡',
    '敌方单位回到基地后能否再进入战场',
    '对方有三张手牌时我可以使用技能吗',
    '我方消灭一个单位后能否触发结算',
    '敌方打出两张反应牌后能否继续响应',
    '我的两张卡都在场上还能再出吗',
    '该阶段结束后是不是进入下一回合',
    '后手玩家可以在回合开始时打出一张装备吗',
    '我方在战场上有单位时，能否从手牌再打出一张',
    '敌方的牌被移走之后会不会触发效果',
    '对方打出单位时，我能否先响应',
    '我方单位在场上但没有装备，能否再装备两件',
    '第五回合开始时可以打出几张牌',
    '第二阶段后，对手能不能再使用反应',
    '我方先手后手顺序如何确定',
    '先手玩家可以在准备阶段打两张卡吗',
    '敌方单位离开战场后，战场是否还由我控制',
    '对方在基地区域打出两张单位牌，怎样计算战力',
    '我方在战斗阶段出一张牌后能否继续出牌',
    '反应阶段之前我可以把一张牌放回手牌吗',
    '当前回合结束后，对方先手是否改变',
)


class NonCardRulesTests(unittest.IsolatedAsyncioTestCase):
    async def test_rules_corpus_has_no_mentions_and_reaches_judge(self):
        self.assertGreaterEqual(len(RULE_QUESTIONS), 80)
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with mock.patch.object(bot.interactions, 'append'), mock.patch('qqbot.Judge') as judge:
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='规则回答。')
            for i, question in enumerate(RULE_QUESTIONS):
                with self.subTest(question=question):
                    self.assertEqual(resolve_mentions(question), [])
                    judge.return_value.reply.reset_mock()
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'rules-21c-{i}', 'author': {'user_openid': 'test-user'},
                        'content': question}})
                    judge.return_value.reply.assert_awaited_once()
                    self.assertNotIn(('test-user',), bot.pending)
                    rendered = '\\n'.join(call.args[1].get('content',
                        call.args[1].get('markdown', {}).get('content', ''))
                        for call in bot.send.await_args_list)
                    self.assertNotIn('本次未能确认问题中是否提到具体卡牌', rendered)

    async def test_rules_corpus_has_no_mentions_and_reaches_judge_after_semantic_timeout(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with (mock.patch.object(bot.interactions, 'append'), mock.patch('qqbot.Judge') as judge,
              mock.patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                side_effect=TimeoutError)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='规则回答。')
            for i, question in enumerate(RULE_QUESTIONS):
                with self.subTest(question=question):
                    self.assertEqual(resolve_mentions(question), [])
                    judge.return_value.reply.reset_mock()
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'rules-timeout-21g-{i}',
                        'author': {'user_openid': 'test-user'}, 'content': question}})
                    self.assertEqual(bot.semantic_recognition_stats[-1]['reason'], 'timeout')
                    judge.return_value.identify_card_mentions.assert_awaited()
                    judge.return_value.reply.assert_awaited_once()
                    self.assertNotIn(('test-user',), bot.pending)
                    rendered = '\\n'.join(call.args[1].get('content',
                        call.args[1].get('markdown', {}).get('content', ''))
                        for call in bot.send.await_args_list)
                    self.assertNotIn('本次未能确认问题中是否提到具体卡牌', rendered)


if __name__ == '__main__':
    unittest.main()
