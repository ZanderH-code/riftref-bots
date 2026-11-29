import unittest

from referee import (CONQUEST_RULES, Judge, reaction_timing_block,
                     retrieve_multi_source_evidence)
from riftsearch import search


K1 = '翻出待命的黄凯南眩晕对手单位，对手反应罡风凯南，还会眩晕吗？'
K3 = ('A玩家7战力单位进攻B玩家控制的有一个迅捷蟹的祖安地沟，B玩家有一个远见面具，'
      'A玩家征服成功触发祖安地沟时，B玩家响应打出橙狮子狗到战场，'
      '最后橙狮子狗是多少战力？')
K4 = ('我的天角牧者在战场上，战场待命一个控潮者，'
      '对手用魅惑把我的天角牧者魅惑去基地，'
      '我可以在天角牧者移动之后，再翻开控潮者把天角牧者移动回战场吗？')
K5 = '彗移动后触发效果丢弃一张装备牌，我能响应他的活跃符文效果，通过横置符文提取费用吗？'


def evidence_codes(question):
    return {str(item.get('code') or '') for item in
            retrieve_multi_source_evidence(question, total_limit=8)}


class MechanismEvidenceTests(unittest.TestCase):
    def test_hidden_source_leaving_adds_811_1_d_3(self):
        codes = evidence_codes(K1)
        self.assertIn('811.1.d.3', codes)
        self.assertIn('811.1.d.3.a', codes)

    def test_rune_reaction_adds_permission_rules_and_timing_prompt(self):
        evidence = retrieve_multi_source_evidence(K5, total_limit=8)
        codes = {str(item.get('code') or '') for item in evidence}
        self.assertTrue({'164.2.a', '430.3', '445.2.c', '430.2'} <= codes)
        self.assertIn('388.1.b', codes)
        self.assertTrue(any(item.get('kind') == 'FAQ'
                            and '散装机械魄罗' in item.get('text', '')
                            for item in evidence))
        block = reaction_timing_block(K5)
        self.assertIn('309.1.a', block)
        self.assertIn('338.1.a.2', block)
        self.assertIn('340.4', block)
        self.assertIn('不要求当前已经有', block)
        self.assertNotIn('310.1.a', codes)

    def test_open_loop_question_keeps_default_timing_rule(self):
        question = '我在普通开环状态有优先行动权，可以打出这张牌吗？'
        self.assertIn('310.1.a', evidence_codes(question))

    def test_conquest_with_unit_entering_adds_followup_battle_rules(self):
        codes = evidence_codes(K3)
        self.assertTrue({'463', '323.8', '462', '468.5'} <= codes)
        self.assertTrue(set(CONQUEST_RULES) <= codes)
        self.assertNotIn('811.1.d.3', codes)

    def test_hidden_text_is_not_inferred_from_scout_wording(self):
        codes = evidence_codes(K3)
        self.assertNotIn('811.1.b', codes)
        self.assertNotIn('811.1.d.3.a', codes)

    def test_reaction_rules_do_not_include_open_loop_default(self):
        question = '对手在结算链上响应打出单位，我能再响应吗？'
        codes = evidence_codes(question)
        block = reaction_timing_block(question)
        self.assertIn('309.1.a', block)
        self.assertIn('338.1.a.2', block)
        self.assertIn('340.4', block)
        self.assertNotIn('310.1.a', codes)
        self.assertNotIn('310.1.a', block)

    def test_hidden_move_control_adds_open_closed_rules(self):
        codes = evidence_codes(K4)
        self.assertTrue({'331.1', '323.5', '323.6.a'} <= codes)


class StubRouter:
    current_model = 'stub'

    def __init__(self):
        self.payload = None

    def reasoning_enabled(self, stage):
        return False

    async def request(self, session, base_url, api_key, payload, timeout,
                      *, stage='reply'):
        self.payload = payload
        return {'choices': [{'message': {'content':
                                         '完整执行该结算项目。[1]'}}]}


class JudgePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_prompt_treats_can_as_extra_permission(self):
        rule = search('rule', rule_number='340.1', limit=1)[0]
        router = StubRouter()
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply('一个结算项目能否在抽牌后响应？',
                                   initial_evidence=[rule])
        prompt = router.payload['messages'][0]['content']
        self.assertIn('“可以在……时……”表示额外许可', prompt)
        self.assertIn('不得改写成排他限制', prompt)
        self.assertIn('309.1.a/338.1.a.2', prompt)
        self.assertIn('不是唯一窗口', prompt)
        self.assertIn('不要求当前', prompt)
        self.assertIn('被横置的符文当时须为活跃', prompt)
        self.assertIn('完整执行', result.body)


if __name__ == '__main__':
    unittest.main()
