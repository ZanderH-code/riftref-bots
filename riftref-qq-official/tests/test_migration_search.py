import json
import unittest
from pathlib import Path

from referee import Referee, clean, retrieve_multi_source_evidence
from riftsearch import DATA, _homophones, mentioned_ambiguous_cards, search


class MigratedSearchTests(unittest.TestCase):
    def test_migrated_data_loads_and_separates_rule_kinds(self):
        self.assertGreater(len(DATA['items']), 4000)
        self.assertTrue(search('rule', rule_number='811.1', limit=3))
        self.assertTrue(search('tournament_rule', query='赛事规则', limit=3))
        self.assertTrue(search('site_index', query='核心规则', limit=3))
        self.assertTrue(search('faq', query='无法执行', limit=3))
        self.assertTrue(search('errata', query='勘误', limit=3))

    def test_card_tags_are_labeled_and_printed_text_is_preserved(self):
        result = search('card', card_name='UNL-080/219', limit=1)[0]
        self.assertIn('当我移动时，抽一张牌，然后弃置一张手牌。', result['text'])
        self.assertIn('When I move, draw 1, then discard 1.', result['text'])
        self.assertTrue(result['text'].endswith('标签：Ionia Hwei'))
        dragon = search('card', card_name='OGN-001/298', limit=1)[0]
        self.assertIn('让我以活跃状态进场。', dragon['text'])
        self.assertIn('have me enter ready.)', dragon['text'])
        self.assertTrue(dragon['text'].endswith('标签：龙'))

    def test_card_printed_text_ending_in_tag_is_not_relabelled(self):
        card = {'id': 'example', 'name': 'Example', 'publicCode': 'TEST-001',
                'abilityText': 'Printed Ionia Hwei', 'tags': ['Ionia', 'Hwei']}
        item = {'kind': 'Card', 'title': 'Example', 'code': 'TEST-001',
                'text': card['abilityText'], 'href': '/zh/cards/?card=example'}
        data = {'items': [item], 'cards': [card], 'errata': {}, 'core': [],
                'tournament': []}
        result = search('card', card_name='Example', limit=1, data=data)[0]
        self.assertEqual(result['text'], 'Printed Ionia Hwei')

    def test_card_lookup_homophone_base_name_and_image_url(self):
        self.assertTrue(search('card', card_name='提莫, 斥候', limit=2))
        results = search('card', card_name='灼焰飞隆', limit=3)
        self.assertTrue(any('需确认' in x['text'] for x in results))
        mistaken = search('card', card_name='金克斯', limit=5)
        self.assertTrue(any('金克丝' in x['title'] and '同音错字候选' in x['text'] for x in mistaken))
        self.assertTrue(any(x.get('localizedBaseName') == '金克丝'
                            for x in _homophones('金克斯', DATA['cards'])))

    def test_regression_cases_search_original_question_for_evidence(self):
        cases = json.loads((Path(__file__).parent / 'ruling-regression-draft.json').read_text())
        referee = Referee()
        self.assertEqual(len(cases), 10)
        for case in cases:
            # Mirrors the legacy retrieval contract: retrieve from question text,
            # then check the required evidence. The test never fetches by href/code.
            evidence = referee.retrieve_multi_source_evidence(case['question'], total_limit=60)
            with self.subTest(case=case['id']):
                for required in case['required_evidence']:
                    self.assertTrue(any(
                        item.get('kind') == required['kind']
                        and (not required.get('code') or item.get('code') == required['code'])
                        and item.get('href') == required['href']
                        and all(token in item.get('text', '') for token in required.get('contains', []))
                        for item in evidence
                    ), f"missing question-retrieved evidence: {required}")

    def test_full_chinese_english_and_code_names_resolve_without_candidate_prompt(self):
        from riftsearch import mentioned_ambiguous_card_groups
        for query in ('金克丝 爆破狂人 打出时必须弃两张牌吗',
                      'Jinx, Demolitionist has an effect?',
                      'OGN-030/298 打出时的效果是什么'):
            with self.subTest(query=query):
                self.assertEqual(mentioned_ambiguous_card_groups(query),[])

    def test_homophone_and_mixed_entities_are_grouped_separately(self):
        from riftsearch import mentioned_ambiguous_card_groups
        typo=mentioned_ambiguous_card_groups('金克斯有什么效果')
        self.assertTrue(typo)
        self.assertTrue(any('同音错字候选' in item.get('text','')
                            for item in typo[0]['results']))
        mixed=mentioned_ambiguous_card_groups('男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的')
        self.assertEqual([group['name'] for group in mixed],['阿狸'])

    def test_english_keywords_resolve_rules_case_insensitively(self):
        from referee import expand_glossary
        for question, code in [('What does Tank mean?', '815.1.b'),
                               ('Explain DEATHKNELL keyword', '808.1.c'),
                               ('How does quick-draw work?', '819.1')]:
            with self.subTest(question=question):
                evidence = retrieve_multi_source_evidence(question, total_limit=6)
                self.assertIn(code, [item.get('code') for item in evidence])
        self.assertNotIn('815.1.b', expand_glossary('tanker'))

    def test_natural_stun_question_retrieves_stun_rule(self):
        for question in ('被晕住的单位还能移动吗', '眩晕的单位能移动吗'):
            with self.subTest(question=question):
                evidence = retrieve_multi_source_evidence(question)
                self.assertIn('424.1', [item.get('code') for item in evidence])
                reminder = next(item for item in evidence if item.get('code') == 'OGN-050/298')
                self.assertIn('卡面提醒文本', reminder['text'])
                self.assertIn('无法造成战斗伤害', reminder['text'])
                self.assertIn('/zh/cards/', reminder['source_url'])

    def test_rule_search_returns_stun_reminder_within_limit(self):
        for query in ('眩晕', 'stun', '424.1'):
            with self.subTest(query=query):
                results = search('rule', query=query, limit=4)
                self.assertLessEqual(len(results), 4)
                self.assertTrue(any(item.get('code') == 'OGN-050/298' and
                                    '卡面提醒文本' in item['text'] and
                                    '无法造成战斗伤害' in item['text'] for item in results))

    def test_keyword_search_includes_printed_card_reminder(self):
        for question in ('Tank keyword是什么意思', '壁垒关键词是什么意思'):
            with self.subTest(question=question):
                evidence = retrieve_multi_source_evidence(question, total_limit=6)
                self.assertIn('815.1.b', [item.get('code') for item in evidence])
                cards = [item for item in evidence if item.get('kind') == 'Card']
                self.assertTrue(any('壁垒' in card.get('text', '') and
                                    '承担伤害' in card.get('text', '') and
                                    '/zh/cards/' in card.get('source_url', '')
                                    for card in cards))

    def test_rule_number_uses_custom_allowed_rules_and_ranks_exact_first(self):
        exact = {'kind': 'Rule', 'code': '999.1', 'title': 'Exact',
                 'text': 'Exact rule', 'href': '/exact'}
        child = {'kind': 'Rule', 'code': '999.1.a', 'title': 'Child',
                 'text': 'Child rule', 'href': '/child'}
        excluded = {'kind': 'Rule', 'code': '999.1', 'title': 'Other',
                    'text': 'Different rule', 'href': '/other'}
        data = {'items': [child, excluded, exact], 'cards': [],
                'core': [dict(exact), dict(child)], 'tournament': [dict(excluded)]}
        core = search('rule', rule_number='999.1', limit=2, data=data)
        self.assertEqual([item['title'] for item in core], ['Exact', 'Child'])
        tournament = search('tournament_rule', rule_number='999.1', limit=1, data=data)
        self.assertEqual([item['title'] for item in tournament], ['Other'])

    def test_glossary_rule_number_is_available_for_keyword_search(self):
        rules=search('rule',rule_number='424.1',limit=1)
        self.assertEqual(rules[0].get('code'),'424.1')

    def test_mixed_ambiguity_keeps_nicknamed_graves_candidate(self):
        candidates = mentioned_ambiguous_cards('男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的')
        self.assertTrue(any(x.get('code') == 'RAD-085/167' for x in candidates))
        self.assertTrue(any(x.get('code') == 'OGN-255/298' for x in candidates))

    def test_legacy_effect_token_cleanup_chinese_and_english(self):
        self.assertEqual(clean('{{2}} {{A}} {{T}} {{强化2红色}}'),
                         '2点法力 任意符文 横置 强化（支付2点法力和红色符文）')
        self.assertEqual(clean(':rb_energy_2: :rb_rune_body: [E] [M]', 'en'),
                         '2 Energy Body rune exhaust Might')
        self.assertEqual(clean(':rb_energy_1::rb_rune_fury:', 'en'),
                         '1 Energy and 1 Fury rune')

    def test_errata_search_only_returns_true_errata_for_the_requested_card(self):
        graves = search('errata', card_name='RAD-085/167',
                        query='格雷福斯 强行突破', limit=3)
        self.assertFalse(graves)
        fox = search('errata', card_name='OGN-255/298', query='九尾妖狐', limit=3)
        self.assertTrue(fox)
        self.assertTrue(all(item.get('kind') == 'Errata' for item in fox))
        self.assertTrue(any('勘误信息' in item.get('text', '') or
                            'correctedRulesText' in item.get('text', '') or
                            '/errata/' in item.get('source_url', '') for item in fox))
        ahri = search('errata', card_name='OGN-066/298', query='阿狸 嫣然狐媚', limit=5)
        self.assertNotIn('Ahri, Inquisitive',
                         [item.get('title') for item in ahri])
        self.assertNotIn('OGN-119/298', ' '.join(item.get('text', '') for item in ahri))

    def test_faq_and_errata_results_keep_article_paths(self):
        faq=search('faq',query='6.6',limit=6)
        self.assertTrue(any('/zh/faq/' in item.get('source_url','') for item in faq))
        errata=search('errata',query='勘误',limit=6)
        self.assertTrue(any('/zh/errata/' in item.get('source_url','') for item in errata))

    def test_card_name_and_partial_code_share_primary_printing(self):
        named=search('card',card_name='金克丝 爆破狂人',limit=2)[0]
        variant=search('card',card_name='OGN-030a/298',limit=2)[0]
        partial=search('card',card_name='OGN-030',limit=2)[0]
        self.assertEqual(named['code'],'OGN-030/298')
        self.assertEqual(variant['code'],'OGN-030a/298')
        for code in ('OGN-030a', 'ogn-030A', 'ogn-030a/298'):
            self.assertEqual(search('card',card_name=code,limit=1)[0]['code'],'OGN-030a/298')
        self.assertEqual(partial['code'],named['code'])
        self.assertIn('OGN-030/298',variant['text'])
        rebel=next(item for item in mentioned_ambiguous_cards('查卡 金克丝')
                   if item.get('title')=='金克丝 反抗者')
        self.assertEqual(rebel['code'],'OGN-202/298')
        self.assertIn('ARC-005/006',rebel['text'])

    def test_single_character_card_lookup_requires_explicit_card_context(self):
        from referee import retrieve_multi_source_evidence
        for query in ('彗','易'):
            self.assertEqual(retrieve_multi_source_evidence(query,total_limit=6),[])
        for name in ('彗','易'):
            candidates=search('card',card_name=name,limit=6)
            self.assertTrue(candidates, name)
            self.assertTrue(all(item.get('kind')=='Card' for item in candidates))
        self.assertTrue(retrieve_multi_source_evidence('易的效果是什么',total_limit=6))

    def test_nickname_and_legend_are_retrieved_from_question(self):
        evidence = retrieve_multi_source_evidence(
            '男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的', 60)
        hrefs = {item.get('href') for item in evidence}
        self.assertIn('/zh/cards/?card=rad-085-167', hrefs)
        self.assertIn('/zh/cards/?card=ogn-255-298', hrefs)


if __name__ == '__main__':
    unittest.main()
