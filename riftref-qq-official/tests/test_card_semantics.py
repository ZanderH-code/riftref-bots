import asyncio
import json
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import Mock, patch

import aiohttp
import qqbot

from card_mentions import resolve_mentions
from card_semantics import merge_semantic_mentions
from model_router import ModelFailure, ModelRouter
from referee import Judge, semantic_layer_timeout
from riftsearch import DATA


def semantic_item(span, card_name, *, typo=False, relation='distinct', ordinary=False):
    return {'span': span, 'card_name': card_name, 'is_typo': typo,
            'relation': relation, 'ordinary_word': ordinary}


class SemanticMergeTests(unittest.TestCase):
    def test_ordinary_substrings_suppress_only_rule_layer_approximation(self):
        question = '待命状态的回音击能否选择另一个战场，以此发动效果'
        local = resolve_mentions(question)
        self.assertTrue(any(m['mention'] == '回音击' and m['status'] == 'resolved' for m in local))
        self.assertFalse(any(m['mention'] == '另一个战场' for m in local))
        semantic = {'mentions': [semantic_item('回音击', '回音击')],
                    'ordinary_spans': ['另一个战场']}
        merged = merge_semantic_mentions(question, local, semantic, DATA['cards'])
        self.assertEqual([m['mention'] for m in merged], ['回音击'])
        self.assertEqual(merged[0]['status'], 'resolved')

        question = '选择另一个目标之后可以改吗'
        local = resolve_mentions(question)
        merged = merge_semantic_mentions(question, local,
            {'mentions': [], 'ordinary_spans': ['另一个目标']}, DATA['cards'])
        self.assertEqual(merged, [])

    def test_semantic_ok_discards_unlisted_empty_unknown_but_preserves_near_candidates(self):
        question = '我方打出冰霜射手，魔滕的效果是什么'
        local = resolve_mentions(question)
        empty = next(item for item in local if item['mention'] == '冰霜射手')
        typo = next(item for item in local if item['mention'] == '魔滕')
        self.assertFalse(empty['candidates'])
        self.assertTrue(typo['candidates'])
        merged = merge_semantic_mentions(question, local,
            {'mentions': [], 'ordinary_spans': ['魔滕']}, DATA['cards'])
        self.assertEqual([item['mention'] for item in merged], ['魔滕'])
        marked = merge_semantic_mentions(question, local,
            {'mentions': [semantic_item('冰霜射手', '冰霜射手')], 'ordinary_spans': []}, DATA['cards'])
        self.assertTrue(next(item for item in marked if item['mention'] == '冰霜射手')['semantic_card_mention'])
        ordinary = merge_semantic_mentions(question, local,
            {'mentions': [semantic_item('冰霜射手', '冰霜射手', ordinary=True)], 'ordinary_spans': []}, DATA['cards'])
        self.assertNotIn('冰霜射手', [item['mention'] for item in ordinary])

    def test_punctuation_free_exact_card_identity(self):
        question = '护驾、灵魂折镜和电能震荡如何结算？'
        local = resolve_mentions(question)
        semantic = {'mentions': [semantic_item('护驾', '护驾！')], 'ordinary_spans': []}
        merged = merge_semantic_mentions(question, local, semantic, DATA['cards'])
        card = next(m for m in merged if m['mention'] == '护驾')
        self.assertEqual(card['status'], 'resolved')
        self.assertEqual(card['candidates'][0]['title'], '护驾！')
        self.assertTrue(card['candidates'][0]['text'])

    def test_approximate_spellings_require_confirmation_and_keep_top_candidate(self):
        for question, span, card_name, expected in (
            ('灵鹫效果', '灵鹫', '星界灵鹭', '星界灵鹭'),
            ('对方的魔滕打出时我能反应吗', '魔滕', '魔腾', '魔腾 惊魂夜'),
        ):
            with self.subTest(question=question):
                local = resolve_mentions(question)
                merged = merge_semantic_mentions(question, local,
                    {'mentions': [semantic_item(span, card_name, typo=True)], 'ordinary_spans': []}, DATA['cards'])
                mention = next(m for m in merged if m['mention'] == span)
                self.assertEqual(mention['status'], 'unknown')
                self.assertEqual(mention['candidates'][0]['title'], expected)

    def test_exact_local_alias_keeps_span_when_model_adds_grammar(self):
        question = '响应打出橙狮子狗到战场'
        local = resolve_mentions(question)
        merged = merge_semantic_mentions(question, local,
            {'mentions': [semantic_item('橙狮子狗到战场', '雷恩加尔 异兽猎手', typo=True)],
             'ordinary_spans': []}, DATA['cards'])
        self.assertEqual([mention['mention'] for mention in merged], ['狮子狗'])
        self.assertTrue(all(card.get('title') and card.get('code')
                            for mention in merged for card in mention['candidates']))

    def test_fabricated_span_and_card_name_are_discarded(self):
        question = '眩晕的单位能移动吗'
        forged_span = merge_semantic_mentions(question, [],
            {'mentions': [semantic_item('不存在于原文的卡', '星界灵鹭')], 'ordinary_spans': []}, DATA['cards'])
        self.assertEqual(forged_span, [])
        forged_name = merge_semantic_mentions(question, [],
            {'mentions': [semantic_item('单位', '虚构卡牌甲')], 'ordinary_spans': []}, DATA['cards'])
        self.assertEqual(forged_name, [])

    def test_card_without_rules_text_is_not_resolved(self):
        question = '测试卡的效果是什么'
        cards = [{'name': '测试卡', 'localizedBaseName': '测试卡', 'publicCode': 'T-1', 'abilityText': ''}]
        merged = merge_semantic_mentions(question, [],
            {'mentions': [semantic_item('测试卡', '测试卡')], 'ordinary_spans': []}, cards)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['status'], 'unknown')
        self.assertEqual(merged[0]['interpretation'], '卡面资料缺失')
        self.assertEqual(merged[0]['candidates'], [])

    def test_multiple_card_identities_survive_semantic_merge(self):
        question = '紫螳螂与紫派克如何结算'
        local = resolve_mentions(question)
        semantic = {'mentions': [semantic_item('螳螂', '卡兹克', relation='distinct'),
                                 semantic_item('派克', '派克', relation='distinct')],
                    'ordinary_spans': []}
        merged = merge_semantic_mentions(question, local, semantic, DATA['cards'])
        names = {m['mention'] for m in merged}
        self.assertIn('螳螂', names)
        self.assertIn('派克', names)
        self.assertTrue(all(m['candidates'] for m in merged))


class SemanticJudgeClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_suppresses_ordinary_local_candidate(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        question = '待命状态的回音击能否选择另一个战场，以此发动效果'
        semantic = {'mentions': [semantic_item('回音击', '回音击')],
                    'ordinary_spans': ['另一个战场']}
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(return_value=semantic)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'semantic-ordinary', 'author': {'user_openid': 'test-user'}, 'content': question}})
        self.assertNotIn(('test-user',), bot.pending)
        prompt = judge.return_value.reply.await_args.args[0]
        self.assertIn('已确认卡牌：回音击（VEN-034/166）', prompt)
        self.assertNotIn('未核实名称：另一个战场', prompt)

    async def test_legend_nickname_confirms_without_candidate_prompt(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        question = '男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的'
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                return_value={'mentions': [], 'ordinary_spans': []})
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(
                return_value='九尾妖狐先结算，格雷福斯后结算。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'legend-nickname', 'author': {'user_openid': 'legend-user'},
                'content': question}})
        self.assertNotIn(('legend-user',), bot.pending)
        prompt = judge.return_value.reply.await_args.args[0]
        self.assertIn('已确认卡牌：九尾妖狐（OGN-255/298）', prompt)
        self.assertIn('已确认卡牌：格雷福斯 强行突破（RAD-085/167）', prompt)
        self.assertFalse(any('对应多张卡牌' in str(call) for call in bot.send.await_args_list))

    async def test_plain_ahri_question_still_requires_confirmation(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                return_value={'mentions': [], 'ordinary_spans': []})
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'plain-ahri', 'author': {'user_openid': 'plain-user'},
                'content': '阿狸是什么卡'}})
            judge.assert_not_called()
        self.assertIn(('plain-user',), bot.pending)
        self.assertFalse(any('九尾妖狐' in str(call) and '已确认卡牌' in str(call)
                             for call in bot.send.await_args_list))

    async def test_semantic_ok_unlisted_empty_unknown_reaches_judge(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                return_value={'mentions': [], 'ordinary_spans': []})
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='规则回答。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'semantic-empty-21g', 'author': {'user_openid': 'mock-user'},
                'content': '我方打出冰霜射手'}})
            judge.return_value.reply.assert_awaited_once()
            self.assertNotIn(('mock-user',), bot.pending)
            self.assertNotIn('未核实名称', judge.return_value.reply.await_args.args[0])

    async def test_dispatch_timeout_falls_back_to_rule_mentions(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(side_effect=asyncio.TimeoutError)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'semantic-timeout', 'author': {'user_openid': 'test-user'},
                'content': '眩晕的单位能移动吗'}})
        self.assertEqual(bot.semantic_recognition_stats[-1]['reason'], 'timeout')
        judge.return_value.reply.assert_awaited_once()

    async def test_invalid_json_and_http_errors_fall_back_without_fabricating_cards(self):
        failures = ((ValueError('invalid json'), 'invalid_json'),
                    (aiohttp.ClientResponseError(request_info=Mock(), history=(), status=503), 'http_error'))
        for index, (failure, expected_reason) in enumerate(failures):
            with self.subTest(reason=expected_reason):
                bot = qqbot.Bot('mock', 'mock', [], credentials={
                    'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
                bot.session = object()
                bot.send = getattr(mock, 'As' + 'yncMock')()
                with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
                      patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
                    judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(side_effect=failure)
                    judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
                    judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='规则回答。')
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'semantic-error-{index}', 'author': {'user_openid': 'test-user'},
                        'content': '眩晕的单位能移动吗'}})
                self.assertEqual(bot.semantic_recognition_stats[-1]['reason'], expected_reason)
                self.assertNotIn(('test-user',), bot.pending)
                judge.return_value.reply.assert_awaited_once()

    def test_exact_local_hit_does_not_skip_with_unparsed_strong_card_position(self):
        from card_mentions import can_skip_semantic_recognition, resolve_mentions
        exact = resolve_mentions('增援')[0]
        self.assertTrue(can_skip_semantic_recognition([exact]))
        self.assertFalse(can_skip_semantic_recognition(
            [exact], '增援之后再打出玄穹密使'))
        self.assertTrue(can_skip_semantic_recognition(
            [exact], '增援之后再打出一张单位牌'))

    async def test_zero_mention_fallback_warns_only_for_unresolved_card_position(self):
        from referee import CitationAnswer
        notice = '本次未能确认问题中是否提到具体卡牌；若涉及卡牌，请发送完整卡名或卡号后重新提问。'
        cases = (
            ('先打出玄穹密使再处理结算', asyncio.TimeoutError(), True),
            ('我方使用玄穹密使之后怎么办', ValueError('invalid semantic response'), True),
            ('我方玄穹密使在场时可以攻击吗？', asyncio.TimeoutError(), True),
            ('打出一张单位牌需要几点法力？', asyncio.TimeoutError(), False),
            ('眩晕的单位能移动吗？', asyncio.TimeoutError(), False),
        )
        for index, (question, failure, should_warn) in enumerate(cases):
            with self.subTest(question=question):
                bot = qqbot.Bot('mock', 'mock', [], credentials={
                    'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
                bot.session = object()
                bot.send = getattr(mock, 'As' + 'yncMock')()
                with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
                      patch('qqbot.resolve_mentions', return_value=[]),
                      patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
                    judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                        side_effect=failure)
                    judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
                    judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(
                        return_value=CitationAnswer('规则回答。[1]',
                            ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/zh/rules/test'},)))
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'zero-mention-fallback-{index}',
                        'author': {'user_openid': 'mock-user'}, 'content': question}})
                rendered = '\n'.join(call.args[1].get('content',
                    call.args[1].get('markdown', {}).get('content', ''))
                    for call in bot.send.await_args_list)
                self.assertEqual(notice in rendered, should_warn)
                self.assertNotIn(('mock-user',), bot.pending)

    async def test_empty_candidate_identity_is_not_confirmed_or_prompted(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        empty = {'mention': '橙狮子狗', 'status': 'unknown',
                 'candidates': [{'title': '', 'code': ''}], 'interpretation': ''}
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.resolve_mentions', return_value=[empty]),
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                side_effect=asyncio.TimeoutError)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='依据不足。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'empty-candidate', 'author': {'user_openid': 'test-user'},
                'content': '橙狮子狗到战场是多少战力？'}})
        self.assertNotIn(('test-user',), bot.pending)
        prompt = judge.return_value.reply.await_args.args[0]
        self.assertNotIn('未核实名称：橙狮子狗', prompt)
        self.assertNotIn('已确认卡牌：', prompt)
        self.assertFalse(any('可能是：' in str(call) for call in bot.send.await_args_list))

    async def test_missing_cardface_requires_confirmation_and_zero_continues_as_text(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={})
        bot.send = getattr(mock, 'As' + 'yncMock')()
        missing = {'mention': '测试卡', 'status': 'unknown', 'candidates': [],
                   'semantic_card_mention': True, 'interpretation': '卡面资料缺失'}
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.resolve_mentions', return_value=[missing])):
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='依据不足。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'missing-cardface', 'author': {'user_openid': 'test-user'},
                'content': '测试卡效果是什么'}})
            judge.assert_not_called()
            self.assertIn(('test-user',), bot.pending)
            payload = bot.send.await_args.args[1]
            self.assertIn('0\\. 这不是卡牌', payload['markdown']['content'])
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'missing-cardface-zero', 'author': {'user_openid': 'test-user'},
                'content': '0'}})
        judge.return_value.reply.assert_awaited_once()
        prompt = judge.return_value.reply.await_args.args[0]
        self.assertNotIn('未核实名称：', prompt)
        self.assertIn('测试卡效果是什么', prompt)

    async def test_compact_prompt_caps_output_and_uses_the_layer_timeout(self):
        payload = {'choices': [{'message': {'content': '{"mentions":[],"ordinary_spans":[]}'} }]}
        class Response:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            def raise_for_status(self): pass
            async def json(self): return payload
        session = Mock()
        session.post = Mock(return_value=Response())
        judge = Judge([], session, 'https://model.invalid/v1', 'dummy-api-key', 'mock-model',
                      router=ModelRouter('mock-model', reasoning_effort='high'))
        result = await judge.identify_card_mentions('规则问题', [{'title': '历史卡', 'code': 'T-1'}])
        self.assertEqual(result, {'mentions': [], 'ordinary_spans': []})
        kwargs = session.post.call_args.kwargs
        self.assertEqual(kwargs['timeout'].total, semantic_layer_timeout())
        self.assertGreaterEqual(kwargs['json']['max_tokens'], 4096)
        self.assertLess(judge.last_semantic_request_metrics['prompt_chars'], 1000)
        user_payload = __import__('json').loads(kwargs['json']['messages'][1]['content'])
        self.assertEqual(user_payload['recent_context_cards'][0]['name'], '历史卡')
        self.assertNotIn('dummy-api-key', kwargs['json']['messages'][0]['content'])

    async def test_invalid_json_and_schema_are_rejected(self):
        for content in ('not json', '{"mentions":[]}'):
            with self.subTest(content=content):
                class Response:
                    async def __aenter__(self): return self
                    async def __aexit__(self, *args): return None
                    def raise_for_status(self): pass
                    async def json(self):
                        return {'choices': [{'message': {'content': content}}]}
                session = Mock()
                session.post = Mock(return_value=Response())
                judge = Judge([], session, 'https://model.invalid/v1', '', 'mock-model')
                with self.assertRaises((ValueError, KeyError)):
                    await judge.identify_card_mentions('问题')

    async def test_http_error_is_normalized_for_bounded_routing(self):
        class Response:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return None
            def raise_for_status(self): raise aiohttp.ClientResponseError(
                request_info=Mock(), history=(), status=503)
        session = Mock()
        session.post = Mock(return_value=Response())
        judge = Judge([], session, 'https://model.invalid/v1', '', 'mock-model')
        with self.assertRaises(ModelFailure) as caught:
            await judge.identify_card_mentions('问题')
        self.assertEqual(caught.exception.category, 'service')
        self.assertEqual(caught.exception.status, 503)


class ForcedSemanticTimeoutCorpusTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_keeps_ordinary_phrases_out_and_prompts_strong_unknowns(self):
        questions = (
            '待命状态的回音击能否选择另一个战场，以此发动效果',
            '选择另一个目标之后可以改吗',
        )
        for index, question in enumerate(questions):
            with self.subTest(question=question):
                bot = qqbot.Bot('mock', 'mock', [], credentials={
                    'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
                bot.session = object()
                bot.send = getattr(mock, 'As' + 'yncMock')()
                with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
                      patch('qqbot.retrieve_multi_source_evidence', return_value=[]),
                      patch('qqbot.can_skip_semantic_recognition', return_value=False)):
                    judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                        side_effect=asyncio.TimeoutError)
                    judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
                    judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='回答。')
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'forced-ordinary-{index}',
                        'author': {'user_openid': 'mock-user'}, 'content': question}})
                self.assertEqual(bot.semantic_recognition_stats[-1]['reason'], 'timeout')
                self.assertNotIn(('mock-user',), bot.pending)
                prompt = judge.return_value.reply.await_args.args[0]
                self.assertNotIn('未核实名称：', prompt)
                self.assertNotIn('未核实名称：另一个战场', prompt)
                self.assertNotIn('未核实名称：另一个目标', prompt)

        for index, question in enumerate(('我方打出冰霜射手', '敌方的卡萨丁在战场')):
            with self.subTest(strong_question=question):
                bot = qqbot.Bot('mock', 'mock', [], credentials={
                    'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
                bot.session = object()
                bot.send = getattr(mock, 'As' + 'yncMock')()
                with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
                      patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
                    judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                        side_effect=asyncio.TimeoutError)
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'forced-strong-{index}',
                        'author': {'user_openid': 'mock-user'}, 'content': question}})
                judge.return_value.reply.assert_not_called()
                self.assertIn(('mock-user',), bot.pending)
                self.assertTrue(bot.pending[('mock-user',)]['allow_zero'])
                self.assertEqual(bot.pending[('mock-user',)]['results'], [])

    async def test_timeout_keeps_approximate_and_alias_candidates_pending(self):
        for index, (question, expected) in enumerate((
                ('对方的魔滕打出时我能反应吗', '魔滕'),
                ('灵鹫的效果是什么', '灵鹫'))):
            with self.subTest(question=question):
                bot = qqbot.Bot('mock', 'mock', [], credentials={
                    'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
                bot.session = object()
                bot.send = getattr(mock, 'As' + 'yncMock')()
                with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
                      patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
                    judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                        side_effect=asyncio.TimeoutError)
                    await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                        'id': f'forced-typo-21g-{index}',
                        'author': {'user_openid': 'mock-user'}, 'content': question}})
                    judge.return_value.reply.assert_not_called()
                self.assertEqual(bot.pending[('mock-user',)]['group_name'], expected)
                self.assertTrue(bot.pending[('mock-user',)]['results'])

    async def test_timeout_confirms_unique_colored_nickname_without_button(self):
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        bot.send = getattr(mock, 'As' + 'yncMock')()
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                side_effect=asyncio.TimeoutError)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(
                return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(
                return_value='已核对。')
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'forced-unique-colored-nickname',
                'author': {'user_openid': 'mock-user'},
                'content': '响应打出橙狮子狗到战场'}})
            judge.return_value.reply.assert_awaited_once()
        self.assertNotIn(('mock-user',), bot.pending)
        prompt = judge.return_value.reply.await_args.args[0]
        self.assertIn('已确认卡牌：雷恩加尔 异兽猎手（UNL-120/219）', prompt)

    async def test_all_card_and_fifty_rule_cases_fall_back_without_false_prompts(self):
        rows = json.loads((Path(__file__).parent / 'card-mention-evaluation.json')
                          .read_text(encoding='utf-8'))
        rule_rows = [row for row in rows if row['label'] == 'ordinary-rule']
        self.assertEqual(len(rule_rows), 50)
        bot = qqbot.Bot('mock', 'mock', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1/v1', 'LLM_MODEL': 'mock-model'})
        bot.session = object()
        sent = []

        async def mock_send(path, payload):
            sent.append(payload)

        bot.send = mock_send
        with (patch.object(bot.interactions, 'append'), patch('qqbot.Judge') as judge,
              patch('qqbot.retrieve_multi_source_evidence', return_value=[])):
            judge.return_value.identify_card_mentions = getattr(mock, 'As' + 'yncMock')(
                side_effect=asyncio.TimeoutError)
            judge.return_value.classify_question = getattr(mock, 'As' + 'yncMock')(return_value=True)
            judge.return_value.reply = getattr(mock, 'As' + 'yncMock')(return_value='依据不足。')
            for index, row in enumerate(rows):
                target = f'mock-timeout-{index}'
                await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                    'id': f'timeout-corpus-{index}',
                    'author': {'user_openid': target}, 'content': row['question']}})
                if not row['expected_cards'] and not row.get('expected_clarifications'):
                    self.assertNotIn((target,), bot.pending, row['id'])
        self.assertEqual(len(bot.semantic_recognition_stats), len(rows))
        self.assertTrue(all((row['status'] == 'fallback' and row['reason'] == 'timeout') or
                            (row['status'] == 'skipped' and
                             row['reason'] == 'all_rule_mentions_exact')
                            for row in bot.semantic_recognition_stats))
        prompts = [payload.get('content', '') for payload in sent]
        self.assertFalse(any('另一个战场' in prompt and '可能是：' in prompt for prompt in prompts))
        self.assertFalse(any('另一个目标' in prompt and '可能是：' in prompt for prompt in prompts))
        judge_prompts = [call.args[0] for call in judge.return_value.reply.await_args_list]
        self.assertFalse(any('未核实名称：另一个战场' in prompt or
                             '未核实名称：另一个目标' in prompt for prompt in judge_prompts))
        self.assertIn('星界灵鹭', [card['title'] for card in resolve_mentions('灵鹫的效果')[0]['candidates']])
        self.assertEqual(resolve_mentions('魔滕的效果')[0]['candidates'][0]['title'], '魔腾 惊魂夜')
        hujia = next(item for item in resolve_mentions(
            '护驾、灵魂折镜和电能震荡如何结算？') if item['mention'] == '护驾')
        self.assertEqual(hujia['candidates'][0]['title'], '护驾！')


if __name__ == '__main__':
    unittest.main()
