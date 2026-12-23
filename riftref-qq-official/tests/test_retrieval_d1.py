import os
import unittest
from unittest import mock

import riftsearch


class CardLookupWithContextTests(unittest.TestCase):
    def test_query_does_not_override_card_name_for_cards(self):
        cases = [
            ('远见面具 独自进攻 独自防守 战力+1', '远见面具', 'OGN-060/298'),
            ('魅惑 获得控制权 移动到基地', '魅惑', 'OGN-043/298'),
            ('祸心陌客 RAD-107/167', '祸心陌客', 'RAD-107/167'),
        ]
        for query, card_name, code in cases:
            with self.subTest(card=card_name):
                results = riftsearch.search('card', query=query,
                                            card_name=card_name, limit=4)
                self.assertTrue(results)
                self.assertEqual(results[0].get('code'), code)

    def test_empty_card_name_keeps_original_query_behavior(self):
        by_query = riftsearch.search('card', query='远见面具', limit=4)
        by_query_with_empty_name = riftsearch.search(
            'card', query='远见面具', card_name='', limit=4)
        self.assertEqual(by_query, by_query_with_empty_name)
        self.assertEqual(by_query[0].get('code'), 'OGN-060/298')

    def test_card_name_still_works_alone(self):
        results = riftsearch.search('card', card_name='远见面具', limit=4)
        self.assertEqual(results[0].get('code'), 'OGN-060/298')


class TournamentRuleRoutingTests(unittest.TestCase):
    def test_rule_kind_routes_number_only_in_tournament(self):
        results = riftsearch.search('rule', rule_number='410.1', limit=4)
        self.assertTrue(results)
        self.assertEqual(results[0].get('code'), '410.1')
        self.assertIn('协议', results[0].get('text', ''))

    def test_tournament_kind_keeps_code(self):
        results = riftsearch.search('tournament_rule', rule_number='410.1',
                                    limit=4)
        self.assertTrue(results)
        self.assertEqual(results[0].get('code'), '410.1')
        self.assertTrue(results[0].get('text', '').strip())

    def test_core_rule_number_still_prefers_core(self):
        results = riftsearch.search('rule', rule_number='740.2.a', limit=4)
        self.assertEqual(results[0].get('code'), '740.2.a')
        self.assertNotIn('Tournament Rules', results[0].get('title', ''))

    def test_tournament_kind_does_not_pull_core_number(self):
        results = riftsearch.search('tournament_rule', rule_number='740.2.a',
                                    limit=4)
        self.assertFalse(any(item.get('code') == '740.2.a' for item in results))


class OtherKindsUnchangedTests(unittest.TestCase):
    def test_rule_keyword_search(self):
        results = riftsearch.search('rule', query='结算链', limit=4)
        self.assertTrue(results)
        self.assertTrue(all(item.get('kind') == 'Rule' for item in results))

    def test_faq_search(self):
        results = riftsearch.search('faq', query='平局', limit=4)
        self.assertTrue(results)
        self.assertTrue(all(item.get('kind') == 'FAQ' for item in results))

    def test_requested_rulebook_page_comes_first(self):
        en, zh = '/pages/riftbound-', '/zh/pages/'
        for query, prefix, title in (
                ('给我英文核心规则的地址', en, 'Core Rules'), ('英文赛事规则链接', en, 'Tournament Rules'),
                ('English core rules link', en, 'Core Rules'), ('中文核心规则的链接', zh, '核心规则'),
                ('核心规则在哪看', zh, '核心规则')):
            with self.subTest(query=query):
                first = riftsearch.search('site_index', query=query, limit=3)[0]
                self.assertIn(title, first['title'])
                self.assertTrue(first['source_url'].startswith('https://riftref.org' + prefix), first['source_url'])
                self.assertNotIn('#', first['source_url'])
        # A rules question that only mentions the rulebook is ranked as before.
        self.assertEqual(riftsearch._requested_rulebooks('核心规则里眩晕怎么规定', 'zh-CN', riftsearch.DATA['index']), [])

    def test_link_question_gives_the_judge_the_english_rulebook(self):
        from referee import retrieve_multi_source_evidence
        evidence = retrieve_multi_source_evidence('给我英文核心规则的地址', total_limit=24)
        self.assertTrue(any('/pages/riftbound-core-rules' in (item.get('source_url') or '') for item in evidence))

    def test_links_written_by_the_model_point_to_the_sources_instead(self):
        from referee import clean_model_markdown
        cleaned = clean_model_markdown('在这里：https://example.invalid/rules 查看')
        self.assertNotIn('example.invalid', cleaned)
        self.assertIn('（见文末来源）', cleaned)

    def test_site_index_search(self):
        results = riftsearch.search('site_index', query='中文', limit=4)
        self.assertTrue(results)
        self.assertTrue(all(item.get('source_url') for item in results))


if __name__ == '__main__':
    unittest.main()


class SearchFixSwitchTests(unittest.TestCase):
    def test_off_restores_query_override_for_cards(self):
        with mock.patch.dict(os.environ, {'RIFTREF_SEARCH_FIX': 'off'}):
            off = riftsearch.search('card', query='远见面具 独自进攻 独自防守 战力+1',
                                    card_name='远见面具', limit=4)
        self.assertEqual(off, [])

    def test_off_keeps_rule_kind_core_only(self):
        with mock.patch.dict(os.environ, {'RIFTREF_SEARCH_FIX': 'off'}):
            off = riftsearch.search('rule', rule_number='410.1', limit=4)
        self.assertFalse(off and off[0].get('code') == '410.1' and '协议' in off[0].get('text', ''))

    def test_default_is_on(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RIFTREF_SEARCH_FIX', None)
            self.assertTrue(riftsearch.search_fix_enabled())
