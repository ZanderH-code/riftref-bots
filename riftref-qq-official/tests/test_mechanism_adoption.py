import unittest

from referee import (Judge, battle_sequence_block, mechanism_correction_instruction,
                     mechanism_rule_block, mechanism_rule_items,
                     mechanism_rules_not_addressed, retrieve_multi_source_evidence)
from riftsearch import search


K1 = '翻出待命的黄凯南眩晕对手单位，对手反应罡风凯南，还会眩晕吗？'
K3 = ('A玩家7战力单位进攻B玩家控制的有一个迅捷蟹的祖安地沟，'
      'B玩家有一个远见面具，A玩家征服成功触发祖安地沟时，'
      'B玩家响应打出橙狮子狗到战场，最后橙狮子狗是多少战力？')


class SequenceRouter:
    current_model = 'stub'

    def __init__(self, contents):
        self.contents = list(contents)
        self.payloads = []

    def reasoning_enabled(self, stage):
        return False

    async def request(self, session, base_url, api_key, payload, timeout,
                      *, stage='reply'):
        self.payloads.append(payload)
        return {'choices': [{'message': {'content': self.contents.pop(0)}}]}


class MechanismAdoptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_mechanism_rules_are_marked_separately_in_prompt(self):
        rule = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        rule['_mechanism_rule'] = True
        router = SequenceRouter([
            '规则 811.1.d.3.a 适用：来源已离场时目标指定失效。[1]'])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply(K1, initial_evidence=[rule])
        prompt = router.payloads[0]['messages'][1]['content']
        system = router.payloads[0]['messages'][0]['content']
        self.assertIn('本题机制专用规则', prompt)
        self.assertIn('只在会改变结论时适用', prompt)
        self.assertIn('[1] 规则 811.1.d.3.a', prompt)
        self.assertIn('特别规则优先于一般规则', system)
        self.assertIn('不必逐条列出', system)
        self.assertNotIn('明确回答可以', system)
        self.assertIn('按规则原文判断', system)
        self.assertIn('盖牌战场控制权', system)
        self.assertIn('目标指定失效', system)
        self.assertIn('仍控制该战场', system)
        self.assertEqual(len(router.payloads), 1)
        self.assertIn('目标指定失效', result.body)
        self.assertNotIn('mechanism_correction', result.body)

    async def test_unhandled_mechanism_rule_triggers_one_correction(self):
        ordinary = {'kind': 'Rule', 'code': '383.2.a.1',
                    'title': '规则 383.2.a.1',
                    'text': '单位被打出时触发的技能会进入结算链并继续结算。',
                    'source_url': 'https://example.test/rule'}
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        router = SequenceRouter([
            '规则 811.1.d.3.a 适用。[2]',
            '规则 811.1.d.3.a 适用：来源已离场时目标指定失效。[2]'])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply(K1, initial_evidence=[ordinary, mechanism])
        self.assertEqual(len(router.payloads), 2)
        correction = router.payloads[1]['messages'][-1]['content']
        self.assertIn('没有处理', correction)
        self.assertIn('811.1.d.3.a', correction)
        self.assertEqual(judge.last_mechanism_metrics['corrected'], True)
        self.assertIn('目标指定失效', result.body)

    async def test_uncited_limiting_rule_does_not_trigger_correction(self):
        ordinary = {'kind': 'Rule', 'code': '383.2.a.1',
                    'title': '规则 383.2.a.1',
                    'text': '单位被打出时触发的技能会进入结算链并继续结算。',
                    'source_url': 'https://example.test/rule'}
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        router = SequenceRouter(['触发的技能会继续结算。[1]'])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply(K1, initial_evidence=[ordinary, mechanism])
        self.assertEqual(len(router.payloads), 1)
        self.assertFalse(hasattr(judge, 'last_mechanism_metrics'))
        self.assertIn('继续结算', result.body)

    async def test_explicitly_inapplicable_rule_does_not_trigger_correction(self):
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        router = SequenceRouter([
            '规则 811.1.d.3.a 不适用：来源仍在场。[1]'])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply(K1, initial_evidence=[mechanism])
        self.assertEqual(len(router.payloads), 1)
        self.assertIn('不适用', result.body)
        self.assertFalse(hasattr(judge, 'last_mechanism_metrics'))

    async def test_correction_failure_keeps_original_answer(self):
        ordinary = {'kind': 'Rule', 'code': '383.2.a.1',
                    'title': '规则 383.2.a.1',
                    'text': '单位被打出时触发的技能会进入结算链并继续结算。',
                    'source_url': 'https://example.test/rule'}
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True

        class FailingRouter(SequenceRouter):
            async def request(self, session, base_url, api_key, payload, timeout,
                              *, stage='reply'):
                self.payloads.append(payload)
                if len(self.payloads) == 1:
                    return {'choices': [{'message': {
                        'content': '规则 811.1.d.3.a 适用。[2]'}}]}
                raise RuntimeError('correction failed')

        router = FailingRouter([])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        result = await judge.reply(K1, initial_evidence=[ordinary, mechanism])
        self.assertEqual(len(router.payloads), 2)
        self.assertIn('规则 811.1.d.3.a 适用。[2]', result.body)
        self.assertEqual(judge.last_mechanism_metrics['corrected'], False)

    async def test_second_unhandled_answer_does_not_correct_again(self):
        ordinary = {'kind': 'Rule', 'code': '383.2.a.1',
                    'title': '规则 383.2.a.1',
                    'text': '单位被打出时触发的技能会进入结算链并继续结算。',
                    'source_url': 'https://example.test/rule'}
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        router = SequenceRouter([
            '规则 811.1.d.3.a 适用。[2]',
            '规则 811.1.d.3.a 适用。[2]'])
        judge = Judge([], object(), 'http://localhost/v1', '', 'stub',
                      search_tool=search, router=router)
        await judge.reply(K1, initial_evidence=[ordinary, mechanism])
        self.assertEqual(len(router.payloads), 2)
        self.assertEqual(judge.last_mechanism_metrics['corrected'], True)

    def test_conquest_rules_are_mechanism_marked(self):
        evidence = retrieve_multi_source_evidence(K3, total_limit=8)
        codes = {item.get('code') for _, item in mechanism_rule_items(evidence)}
        self.assertTrue({'323.2.a', '466.2.c.3.a', '740.2.a'} <= codes)

    def test_hidden_card_in_question_adds_battlefield_control_rule(self):
        question = '护驾、灵魂折镜和电能震荡如何结算？'
        evidence = retrieve_multi_source_evidence(question, total_limit=8)
        codes = {item.get('code') for _, item in mechanism_rule_items(evidence)}
        self.assertIn('811.1.b', codes)

    def test_non_limiting_rules_never_trigger_correction(self):
        mechanism = search('rule', rule_number='331.1', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        evidence = [mechanism]
        self.assertEqual(len(mechanism_rules_not_addressed(
            '回答。', evidence, [])), 0)
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 331.1 是相关规则。', evidence, [])), 0)

    def test_limiting_rule_accepts_explicit_rejection(self):
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        evidence = [mechanism]
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 811.1.d.3.a 不适用：来源仍在场。', evidence, [])), 0)
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 811.1.d.3.a 适用：目标指定失效。[1]', evidence, [1])), 0)

    def test_cited_rule_without_stated_consequence_is_unhandled(self):
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 811.1.d.3.a 适用。[1]', [mechanism], [1])), 1)
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 811.1.d.3.a 适用：目标指定失效。[1]', [mechanism], [1])), 0)

    def test_mechanism_block_does_not_demand_per_rule_listing(self):
        items = [(1, search('rule', rule_number='331.1', limit=1)[0])]
        block = mechanism_rule_block(items)
        self.assertIn('只在会改变结论时适用', block)
        self.assertNotIn('必须逐条', block)
        self.assertNotIn('不得沉默跳过', block)

    def test_correction_instruction_asks_for_brief_targeted_fix(self):
        mechanism = search('rule', rule_number='811.1.d.3.a', limit=1)[0]
        instruction = mechanism_correction_instruction([(2, mechanism)])
        self.assertIn('不要逐条罗列无关规则', instruction)
        self.assertIn('不要重复全文', instruction)
        self.assertIn('811.1.d.3.a', instruction)

    def test_limiting_rule_cited_with_consequence_needs_no_correction(self):
        mechanism = search('rule', rule_number='323.5', limit=1)[0]
        mechanism['_mechanism_rule'] = True
        evidence = [mechanism]
        self.assertEqual(len(mechanism_rules_not_addressed(
            '没有单位占据时失去控制权。[1]', evidence, [1])), 0)
        self.assertEqual(len(mechanism_rules_not_addressed(
            '规则 323.5 适用。[1]', evidence, [1])), 1)

    def test_combat_question_gets_step_order_instruction(self):
        block = battle_sequence_block(K3)
        self.assertIn('战斗伤害→清理摧毁→征服/据守', block)
        self.assertIn('仍有两名敌对玩家的单位', block)
        self.assertIn('新的待发生战斗', block)
        self.assertIn('在新战斗中再次检查', block)
        self.assertEqual(battle_sequence_block(K1), '')


if __name__ == '__main__':
    unittest.main()
