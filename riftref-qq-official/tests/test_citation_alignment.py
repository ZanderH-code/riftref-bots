import re
import unittest
from unittest.mock import patch

from aiohttp import web, ClientSession

import referee
from referee import (INITIAL_EVIDENCE_LIMIT, Judge, align_citations, citation_records,
                     drop_unconfirmed_same_base, resolve_citations,
                     retrieve_multi_source_evidence)
from riftsearch import search as local_search


Q1_PLAIN = '男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的'
Q1_CONFIRMED = ('问题\n已确认卡牌：九尾妖狐（OGN-255/298）\n'
                '已确认卡牌：格雷福斯 强行突破（RAD-085/167）\n' + Q1_PLAIN)
Q2 = '当我使用了一张卡牌，但其所有效果都无法执行，我是否成功打出了它？'
Q3 = '一个结算项目的效果是抽一张牌，然后弃置一张手牌，可以在抽牌和弃牌之间响应吗？'

AHRI_UNITS = ('阿狸 嫣然狐媚', '阿狸 天真绮梦', '阿狸 自信闪耀')


def citations(text):
    return [int(value) for group in re.findall(r'\[([^\]]+)\]', text)
            for value in re.findall(r'\d+', group)]


def q2_faq_number(evidence):
    return next(number for number, item in enumerate(evidence, 1) if '问题 1.1' in item['title'])


class CitationAlignmentTests(unittest.TestCase):
    def test_thresholds_are_fixed(self):
        # Calibrated on the three regressions plus the 22-case benchmark; the
        # scoring scale is sqrt(claim recall * evidence precision) + phrase bonus.
        self.assertEqual(referee.CITATION_MIN_SUPPORT, 0.06)
        self.assertEqual(referee.CITATION_MIN_MATCH, 3.0)
        self.assertEqual(referee.CITATION_IMPROVEMENT, 0.04)
        self.assertEqual(referee.CITATION_STRONG_SUPPORT, 0.20)
        self.assertEqual(referee.CITATION_UNIQUE_PHRASE_BONUS, 0.15)
        self.assertEqual(referee.CITATION_MAX_UNIQUE_BONUS, 0.30)
        self.assertEqual(referee.CITATION_MIN_CLAIM_WEIGHT, 20)

    def test_citation_validation_is_unchanged_by_the_display_cap(self):
        # Fixed expectations captured from f4995b9, before the 32i display cap.
        # Citation resolution and alignment must not shrink to five sources.
        evidence = [
            {'kind': 'Rule', 'title': f'规则 {number}.1', 'code': f'{number}.1',
             'text': '完整执行该结算项目后才能继续。',
             'source_url': f'https://riftref.org/{number}'}
            for number in range(1, 20)
        ]
        self.assertEqual(
            resolve_citations('结论 [1, 19] [2-5] [99] [7-3]', 19),
            ('结论 [1, 19] [2, 3, 4, 5]', [1, 2, 3, 4, 5, 19]))
        self.assertEqual(resolve_citations('[17-25]', 19),
                         ('[17, 18, 19]', [17, 18, 19]))
        self.assertEqual(
            align_citations('完整执行该结算项目后才能继续。[1][2]', evidence),
            ('完整执行该结算项目后才能继续。[1][2]', [1, 2]))
        self.assertEqual(
            align_citations('抽一张牌然后弃一张牌。\n完整执行该结算项目后才能继续。[3][99]',
                            evidence),
            ('抽一张牌然后弃一张牌。\n完整执行该结算项目后才能继续。[3]', [3]))
        records = citation_records(evidence, range(1, 20))
        self.assertEqual(len(records), 19)
        self.assertEqual([record['n'] for record in records], list(range(1, 20)))

    def test_q1_misnumbered_citations_are_realigned(self):
        evidence = retrieve_multi_source_evidence(Q1_PLAIN, total_limit=8)
        errata = local_search('errata', card_name='OGN-255/298',
                              query='九尾妖狐', limit=1)
        evidence = evidence + errata[:1]
        self.assertGreaterEqual(len(evidence), 9)
        text = ('格雷福斯是英雄单位，进攻时造成伤害。[2]'
                ' 双方效果按初始结算链顺序处理。[5][6]')
        aligned, refs = align_citations(text, evidence)
        self.assertEqual(refs, [4, 8])
        self.assertIn('造成伤害。[4]', aligned)
        self.assertIn('结算链顺序处理。[8]', aligned)
        self.assertNotIn('[2]', aligned)
        self.assertNotIn('[5]', aligned)
        self.assertNotIn('[6]', aligned)

    def test_q2_misnumbered_citations_are_realigned(self):
        evidence = retrieve_multi_source_evidence(Q2, total_limit=INITIAL_EVIDENCE_LIMIT)
        faq = q2_faq_number(evidence)
        correct = f'该 FAQ 明确说明，即使所有效果都无法执行，仍视为成功打出。[{faq}]'
        text = ('是的，仍视为成功打出并完成结算，但所有效果都无法执行时不产生效果。[1][2] '
                + correct)
        aligned, refs = align_citations(text, evidence)
        # The first sentence is supported by the rule, the FAQ, or both.
        self.assertIn(faq, refs)
        self.assertRegex(aligned, r'不产生效果。\[\d+\]')
        self.assertIn(correct, aligned)
        self.assertNotIn('[1]', aligned)
        self.assertNotIn('[2]', aligned)

    def test_q3_misnumbered_citations_are_realigned(self):
        evidence = retrieve_multi_source_evidence(Q3, total_limit=8)
        correct = '完整执行该结算项目后才能继续。[4]'
        text = ('不能。需要完整执行该结算项目，抽牌和弃牌之间没有响应时机。[1][2] '
                + correct)
        aligned, refs = align_citations(text, evidence)
        self.assertEqual(refs, [4])
        self.assertIn('没有响应时机。[4]', aligned)
        self.assertIn(correct, aligned)
        self.assertNotIn('[1]', aligned)
        self.assertNotIn('[2]', aligned)

    def test_supported_citation_is_left_unchanged(self):
        evidence = retrieve_multi_source_evidence(Q3, total_limit=8)
        text = '完整执行该结算项目后才能继续。[4]'
        aligned, refs = align_citations(text, evidence)
        self.assertEqual(aligned, '完整执行该结算项目后才能继续。[4]')
        self.assertEqual(refs, [4])

    def test_topically_overlapping_wrong_rule_is_replaced(self):
        codes = ['190.6.b', '340.1', '323.4', '312.1.b', '340.4',
                 '142.4.b', '312.1', '320.1', '340.3']
        evidence = []
        for code in codes:
            found = local_search('rule', rule_number=code, limit=1)
            if found:
                evidence.append(found[0])
        text = ('结算项目开始结算后，要完整执行其效果；抽牌只是这个效果中的一步，'
                '完成抽牌不会因此单独授予优先行动权。[1]')
        aligned, refs = align_citations(text, evidence)
        self.assertEqual(refs, [2])
        self.assertTrue(aligned.endswith('。[2]'))
        self.assertNotIn('[1]', aligned)

    def test_long_rule_text_does_not_become_strong_support(self):
        evidence = retrieve_multi_source_evidence(Q3, total_limit=8)
        for code in ('190.6.b', '335'):
            found = local_search('rule', rule_number=code, limit=1)
            self.assertTrue(found, code)
            evidence.extend(found[:1])

        def number_for(code):
            return next(index + 1 for index, item in enumerate(evidence)
                        if item.get('code') == code)

        cited = number_for('190.6.b')
        expected = number_for('340.1')
        text = ('抽一张牌和弃置一张手牌都属于该结算项目的效果；结算时必须完整执行整个效果，'
                '因此抽牌后要继续弃牌，中间没有获得优先行动权的窗口可供响应。'
                f'[{cited}]')
        aligned, refs = align_citations(text, evidence)
        self.assertEqual(refs, [expected])
        self.assertNotIn(f'[{cited}]', aligned)
        self.assertTrue(aligned.endswith(f'[{expected}]'))

    def test_confirmed_legend_drops_unconfirmed_same_base_cards(self):
        evidence = retrieve_multi_source_evidence(Q1_CONFIRMED, total_limit=8)
        titles = [item.get('title', '') for item in evidence]
        for title in AHRI_UNITS:
            self.assertNotIn(title, titles)
        self.assertIn('九尾妖狐', titles)
        self.assertIn('格雷福斯 强行突破', titles)

    def test_explicitly_named_same_base_card_is_kept(self):
        question = Q1_CONFIRMED + '\n另外，阿狸 天真绮梦 的卡面是什么？'
        evidence = retrieve_multi_source_evidence(question, total_limit=8)
        titles = [item.get('title', '') for item in evidence]
        self.assertIn('阿狸 天真绮梦', titles)
        self.assertNotIn('阿狸 嫣然狐媚', titles)
        self.assertNotIn('阿狸 自信闪耀', titles)

    def test_confirmed_hero_drops_other_printings_of_same_base(self):
        question = ('问题\n已确认卡牌：阿狸 天真绮梦（OGN-119/298）\n' + Q1_PLAIN)
        evidence = retrieve_multi_source_evidence(question, total_limit=8)
        titles = [item.get('title', '') for item in evidence]
        self.assertIn('阿狸 天真绮梦', titles)
        self.assertNotIn('阿狸 嫣然狐媚', titles)
        self.assertNotIn('阿狸 自信闪耀', titles)

    def test_no_confirmation_keeps_candidate_cards(self):
        evidence = retrieve_multi_source_evidence(Q1_PLAIN, total_limit=8)
        titles = [item.get('title', '') for item in evidence]
        self.assertTrue(any(title in AHRI_UNITS for title in titles))

    def test_drop_helper_is_idempotent(self):
        evidence = retrieve_multi_source_evidence(Q1_CONFIRMED, total_limit=8)
        dropped = drop_unconfirmed_same_base(evidence, Q1_CONFIRMED)
        self.assertEqual(dropped, evidence)


class CitationAlignmentIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def _reply(self, query, evidence, content):
        requests = []

        async def completion(request):
            body = await request.json()
            requests.append(body)
            if len(requests) < 5:
                return web.json_response({'choices': [{'message': {'tool_calls': [{
                    'id': f'call-{len(requests)}', 'type': 'function',
                    'function': {'name': 'search_riftref',
                                 'arguments': '{"kind":"rule","query":"none"}'}}]}}]})
            return web.json_response({'choices': [{'message': {'content': content}}]})

        app = web.Application()
        app.router.add_post('/chat/completions', completion)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            with patch('referee.retrieve_multi_source_evidence', return_value=evidence):
                async with ClientSession() as session:
                    return await Judge(
                        [], session, f'http://127.0.0.1:{port}', '', 'mock',
                        search_tool=lambda **kwargs: []).reply(query)
        finally:
            await runner.cleanup()

    async def test_mock_q1_wrong_numbers_are_corrected_before_send(self):
        evidence = retrieve_multi_source_evidence(Q1_CONFIRMED, total_limit=8)
        result = await self._reply(
            Q1_CONFIRMED, evidence,
            '格雷福斯是英雄单位，进攻时造成伤害。[1]'
            ' 双方效果按初始结算链顺序处理。[3][6]')
        self.assertEqual(citations(result.body), [2, 5])
        self.assertEqual([record['n'] for record in result.references[:2]], [2, 5])
        self.assertIn('格雷福斯', result.references[0]['title'])
        self.assertIn('亚索', result.references[1]['title'])

    async def test_mock_q2_wrong_numbers_are_corrected_before_send(self):
        evidence = retrieve_multi_source_evidence(Q2, total_limit=INITIAL_EVIDENCE_LIMIT)
        faq = q2_faq_number(evidence)
        result = await self._reply(
            Q2, evidence,
            '是的，仍视为成功打出并完成结算，但所有效果都无法执行时不产生效果。[1][2]'
            f' 该 FAQ 明确说明，即使所有效果都无法执行，仍视为成功打出。[{faq}]')
        self.assertFalse({1, 2} & set(citations(result.body)))
        titles = {record['n']: record['title'] for record in result.references}
        self.assertIn('问题 1.1', titles[faq])

    async def test_mock_q3_wrong_numbers_are_corrected_before_send(self):
        evidence = retrieve_multi_source_evidence(Q3, total_limit=8)
        result = await self._reply(
            Q3, evidence,
            '不能。需要完整执行该结算项目，抽牌和弃牌之间没有响应时机。[1][2]'
            ' 完整执行该结算项目后才能继续。[4]')
        self.assertEqual(set(citations(result.body)), {4})
        self.assertEqual(result.references[0]['n'], 4)
        self.assertIn('340.1', result.references[0]['title'])

    async def test_all_citations_unsupported_falls_back_instead_of_unsourced(self):
        evidence = retrieve_multi_source_evidence(Q3, total_limit=8)
        content = '今天天气晴朗，适合去公园散步，顺便购买新鲜水果和蔬菜回家做饭。[1][2]'
        _, refs = align_citations(content, evidence)
        self.assertEqual(refs, [])
        result = await self._reply(Q3, evidence, content)
        self.assertIn('依据不足', result.body)
        self.assertNotIn('天气晴朗', result.body)


if __name__ == '__main__':
    unittest.main()
