import json
import unittest
from pathlib import Path

from card_mentions import resolve_mentions


class CardMentionsTests(unittest.TestCase):
    def test_legend_nickname_resolves_unique_legend_and_keeps_other_ambiguity(self):
        results = resolve_mentions('男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的')
        by_mention = {item['mention']: item for item in results}
        self.assertEqual(by_mention['男枪']['status'], 'resolved')
        self.assertEqual(by_mention['男枪']['candidates'][0]['title'], '格雷福斯 强行突破')
        self.assertEqual(by_mention['阿狸']['status'], 'resolved')
        self.assertEqual(by_mention['阿狸']['candidates'][0]['title'], '九尾妖狐')
        for question in ('阿狸是什么卡', '阿狸头疼怎么办', '阿狸头部的效果是什么'):
            with self.subTest(question=question):
                mention = next(item for item in resolve_mentions(question)
                               if item['mention'] == '阿狸')
                self.assertEqual(mention['status'], 'ambiguous')
                self.assertGreater(len(mention['candidates']), 1)
        cards = [
            {'name': '阿狸 英雄', 'localizedBaseName': '阿狸',
             'englishName': 'Ahri, Hero', 'tags': ['Ahri'],
             'cardTypes': ['英雄单位'], 'publicCode': 'TST-001'},
            {'name': '传奇甲', 'localizedBaseName': '传奇甲',
             'englishName': 'Legend A', 'tags': ['Ahri'],
             'cardTypes': ['传奇'], 'publicCode': 'TST-002'},
            {'name': '传奇乙', 'localizedBaseName': '传奇乙',
             'englishName': 'Legend B', 'tags': ['Ahri'],
             'cardTypes': ['传奇'], 'publicCode': 'TST-003'},
        ]
        multiple = resolve_mentions('阿狸头', cards)
        self.assertEqual(len(multiple), 1)
        self.assertEqual(multiple[0]['status'], 'ambiguous')
        self.assertEqual({card['title'] for card in multiple[0]['candidates']},
                         {'传奇甲', '传奇乙'})

    def test_exact_forms_and_printing_dedup(self):
        result = resolve_mentions('星界灵鹭')
        self.assertEqual(result[0]['status'], 'resolved')
        self.assertEqual(result[0]['candidates'][0]['title'], '星界灵鹭')
        card = {'name': '测试卡', 'localizedBaseName': '测试', 'englishName': 'Test Card',
                'publicCode': 'ABC-001', 'id': 'one'}
        second = {**card, 'publicCode': 'ABC-002', 'id': 'two'}
        for query in ('测试卡', '测试', 'Test Card', 'ABC-002'):
            result = resolve_mentions(query, [card, second])
            self.assertEqual(result[0]['status'], 'resolved')
            self.assertEqual(len(result[0]['candidates']), 1)
            if query == 'ABC-002':
                self.assertEqual(result[0]['candidates'][0]['code'], 'ABC-002')

    def test_nicknames_colors_and_ambiguity(self):
        results = resolve_mentions('橙螳螂和男枪')
        self.assertEqual([r['mention'] for r in results], ['螳螂', '男枪'])
        self.assertEqual(results[0]['status'], 'resolved')
        self.assertIn('进化猎手', results[0]['candidates'][0]['title'])
        self.assertTrue(all('格雷福斯' in c['title'] for c in results[1]['candidates']))
        self.assertEqual(resolve_mentions('螳螂')[0]['status'], 'ambiguous')
        self.assertIn('恐怖畸变', resolve_mentions('紫螳螂')[0]['candidates'][0]['title'])

    def test_unknown_bird_and_typo_with_exact(self):
        bird = resolve_mentions('大鸟的效果')[0]
        self.assertEqual(bird['status'], 'unknown')
        self.assertLessEqual(len(bird['candidates']), 8)
        results = resolve_mentions('打出灵鹫后使用增援')
        self.assertEqual([r['mention'] for r in results], ['灵鹫', '增援'])
        self.assertEqual(results[0]['status'], 'unknown')
        self.assertIn('星界灵鹭', [c['title'] for c in results[0]['candidates']])
        self.assertEqual(results[1]['status'], 'resolved')
        self.assertEqual(resolve_mentions('查卡 龘靐齉爩')[0]['status'], 'unknown')
        result = resolve_mentions('查一下灵鹫', [{'name': '星界灵鹭'}])
        self.assertEqual((result[0]['mention'], result[0]['status']), ('灵鹫', 'unknown'))

    def test_colors_match_bilingual_rune_tokens_in_catalog(self):
        from card_mentions import _ALIASES
        from riftsearch import DATA
        colors = {'红': 'Fury', '绿': 'Calm', '蓝': 'Mind',
                  '橙': 'Body', '黄': 'Order', '紫': 'Chaos'}
        self.assertEqual(_ALIASES['colors'], colors)
        for color, domain in colors.items():
            with self.subTest(color=color):
                self.assertTrue(any('{{' + color + '色}}' in card.get('abilityText', '') and
                                    ':rb_rune_' + domain.casefold() + ':' in card.get('englishAbilityText', '').casefold()
                                    for card in DATA['cards']))

    def test_typo_with_exact_card_and_non_card_questions(self):
        results = resolve_mentions('增援和灵鹫的技能是什么？')
        self.assertEqual([(r['mention'], r['status']) for r in results],
                         [('增援', 'resolved'), ('灵鹫', 'unknown')])
        self.assertIn('星界灵鹭', [card['title'] for card in results[1]['candidates']])
        for question in ('眩晕的单位能移动吗', '法术对决阶段是什么', '424.1', '今天天气怎么样', '强攻的效果是什么'):
            with self.subTest(question=question):
                self.assertEqual(resolve_mentions(question), [])

    def test_dedup_and_approximation_limits(self):
        cards = [{'name': name, 'id': str(i)} for i, name in enumerate(
            ['星界灵鹭', '星界灵鸦', '星界灵猫', '星界灵犬', '星界灵蛇', '星界灵龙', '其他鹫'])]
        result = resolve_mentions('打出灵鹫后把灵鹫移走', cards)
        self.assertEqual([r['mention'] for r in result], ['灵鹫'])
        self.assertEqual(result[0]['candidates'][0]['title'], '星界灵鹭')
        self.assertLessEqual(len(result[0]['candidates']), 5)
        self.assertNotIn('其他鹫', [c['title'] for c in result[0]['candidates']])

    def test_patterns_ranking_and_rule_headings(self):
        cards = [{'name': '流星河'}, {'name': '火流星'}, {'name': '流心'},
                 {'name': '卡组构筑'}, {'name': '法盾'}]
        for text in ('将流辛移走', '把流辛移走', '我方的流辛的效果'):
            with self.subTest(text=text):
                result = resolve_mentions(text, cards)
                self.assertEqual(result[0]['mention'], '流辛')
                self.assertEqual(result[0]['candidates'][0]['title'], '流心')
        self.assertEqual(resolve_mentions('卡组构筑的规则是什么', cards), [])
        self.assertEqual(resolve_mentions('法盾的效果是什么', cards), [])

    def test_birds_tag_order_filter_and_limit(self):
        cards = [{'name': '赤鸦'}, {'name': '白鸽'}, {'name': '夜鸟'},
                 {'name': '天鹰'}, {'name': '云凤'}, {'name': 'Tagged', 'tags': ['Bird']}]
        cards += [{'name': f'鸟{i}'} for i in range(10)]
        candidates = resolve_mentions('大鸟的效果', cards)[0]['candidates']
        titles = [c['title'] for c in candidates]
        self.assertEqual(titles[0], 'Tagged')
        self.assertEqual(len(titles), 8)
        self.assertNotIn('赤鸦', titles)
        self.assertNotIn('白鸽', titles)

    def test_reported_questions_have_no_card_mentions(self):
        questions = ('眩晕的单位，它还能移动吗？', '它是什么',
                     '对手使用了反应牌，我能回应吗', '敌方的英雄在战场上，我能打出装备吗',
                     '我方的据点被占领了怎么办', '眩晕的单位能移动吗', '法术对决阶段是什么',
                     '424.1', '经验是什么意思', '如何计算得分', '待命的牌被翻开时能否响应',
                     '我能打出装备呢', '我能打出装备了吗')
        for question in questions:
            with self.subTest(question=question):
                self.assertEqual(resolve_mentions(question), [])

    def test_real_typo_sentence_normalizes_and_deduplicates(self):
        question = '我方回合第一张卡使用增援，将灵鹫打入自己控制的战场，能否启动灵鹫的效果'
        mentions = resolve_mentions(question)
        self.assertEqual([m['mention'] for m in mentions], ['增援', '灵鹫'])
        self.assertEqual(mentions[0]['status'], 'resolved')
        self.assertIn('星界灵鹭', [c['title'] for c in mentions[1]['candidates']])
        for action in ('将灵鹫打入', '把灵鹫放入', '将灵鹫移动到'):
            with self.subTest(action=action):
                self.assertEqual(resolve_mentions(action + '自己控制的战场')[0]['mention'], '灵鹫')
        for prefix in ('能否启动', '是否可以发动', '可否让', '将把再后时', '时', '后'):
            with self.subTest(prefix=prefix):
                mentions = resolve_mentions(prefix + '灵鹫的效果呢')
                self.assertEqual([m['mention'] for m in mentions], ['灵鹫'])

    def test_only_unique_homophones_are_corrected(self):
        from card_mentions import correct_unique_homophones
        text, found = correct_unique_homophones('远古巨龙征服希拉纳修道院可以抽牌吗')
        self.assertEqual(text, '远古巨龙征服希拉娜修道院可以抽牌吗')
        self.assertEqual([(typo, card['name']) for typo, card in found], [('希拉纳修道院', '希拉娜修道院')])
        # Several cards, a similar name with another sound, and exact names stay untouched.
        for text in ('蓝戴安娜先触发吗', '灼焰飞虎能进攻吗', '灼焰飞龙能进攻吗'):
            self.assertEqual(correct_unique_homophones(text), (text, []))

    def test_21c_name_boundaries_and_homophone_candidates(self):
        for question, expected in (('我方打出冰霜射手', '冰霜射手'),
                                   ('敌方的卡萨丁在战场', '卡萨丁')):
            with self.subTest(question=question):
                mentions = resolve_mentions(question)
                self.assertEqual([m['mention'] for m in mentions], [expected])
        typo = resolve_mentions('魔滕的效果是什么')
        self.assertEqual(typo[0]['mention'], '魔滕')
        self.assertEqual(typo[0]['candidates'][0]['title'], '魔腾 惊魂夜')
        heron = resolve_mentions('灵鹫的效果如何')
        self.assertEqual(heron[0]['candidates'][0]['title'], '星界灵鹭')
        from card_mentions import _similar_shape
        self.assertTrue(_similar_shape('灵鹫', '灵鹭'))

    def test_real_bird_sentence_has_one_prompt_and_includes_heron(self):
        mentions = resolve_mentions('我方大鸟在战场，大鸟的减费效果，是否在魔腾打出后适用？')
        self.assertEqual([m['mention'] for m in mentions], ['大鸟', '魔腾'])
        candidates = mentions[0]['candidates']
        self.assertLessEqual(len(candidates), 8)
        self.assertIn('星界灵鹭', [c['title'] for c in candidates])
        self.assertNotIn('Bird', [c['title'] for c in candidates])
        from riftsearch import DATA
        token_bird = next(c for c in DATA['cards'] if c.get('name') == 'Bird')
        self.assertIn('Token', token_bird.get('superTypes', []))
        self.assertTrue(all(not any(word in (c['title'] + c.get('englishName', '')).casefold()
                                    for word in ('鸦', '鸽', 'crow', 'pigeon')) for c in candidates))

    def test_approximate_substrings_ranking_and_two_character_constraints(self):
        from card_mentions import _approximate
        cards = [{'name': '流青'}, {'name': '流心'}, {'name': '流星河'},
                 {'name': '星流心'}, {'name': '其他'}]
        for phrase in ('流辛', '若流辛', '若流辛则'):
            with self.subTest(phrase=phrase):
                _, normalized, candidates = _approximate(phrase, cards)
                self.assertEqual(normalized, '流辛')
                self.assertEqual(candidates[0]['title'], '流心')
                self.assertNotIn('其他', [c['title'] for c in candidates])
        # A matching full base outranks even a homophone.
        _, _, candidates = _approximate('流辛', cards + [{'name': '流辛 初啼', 'localizedBaseName': '流辛'}])
        self.assertEqual(candidates[0]['title'], '流辛 初啼')
        for card_name in ('流', '流辛河', '其他'):
            with self.subTest(card=card_name):
                self.assertEqual(_approximate('流辛', [{'name': card_name}])[2], [])

    def test_weak_ordinary_phrases_are_not_card_mentions(self):
        for question, expected in (
                ('待命状态的回音击能否选择另一个战场，以此发动效果', '另一个战场'),
                ('选择另一个目标之后可以改吗', '另一个目标')):
            with self.subTest(question=question):
                mentions = resolve_mentions(question)
                self.assertNotIn(expected, [mention['mention'] for mention in mentions])

    def test_unknown_strong_positions_and_shape_typos_are_retained(self):
        for question, expected in (
                ('我方打出冰霜射手', '冰霜射手'),
                ('敌方的卡萨丁在战场', '卡萨丁')):
            with self.subTest(question=question):
                mention = next(item for item in resolve_mentions(question)
                               if item['mention'] == expected)
                self.assertEqual(mention['status'], 'unknown')
                self.assertEqual(mention['candidates'], [])
        self.assertEqual(resolve_mentions('对方的魔滕打出时我能反应吗')[0]['candidates'][0]['title'],
                         '魔腾 惊魂夜')
        self.assertEqual(resolve_mentions('魔滕的效果是什么')[0]['candidates'][0]['title'],
                         '魔腾 惊魂夜')
        self.assertEqual(resolve_mentions('打出一个冰霜射手'), [])

    def test_fullwidth_punctuation_card_match_and_rengar_alias_span(self):
        mentions = resolve_mentions('护驾、灵魂折镜和电能震荡如何结算？')
        hujia = next(mention for mention in mentions if mention['mention'] == '护驾')
        self.assertEqual(hujia['status'], 'resolved')
        self.assertEqual(hujia['candidates'][0]['title'], '护驾！')
        rengar = resolve_mentions('响应打出橙狮子狗到战场')[0]
        self.assertEqual(rengar['mention'], '橙狮子狗')
        self.assertEqual(rengar['status'], 'resolved')
        self.assertTrue(rengar['candidates'])
        self.assertEqual(len(rengar['candidates']), 1)
        self.assertEqual(rengar['candidates'][0]['title'], '雷恩加尔 异兽猎手')
        self.assertIn('按Body域理解为 雷恩加尔 异兽猎手', rengar['interpretation'])
        self.assertTrue(all(card.get('title') and card.get('code') for card in rengar['candidates']))
        aliases = json.loads((Path(__file__).parents[1] / 'data' / 'card-aliases.json')
                             .read_text(encoding='utf-8'))['nicknames']
        self.assertTrue(aliases['狮子狗']['requires_confirmation'])
        english = json.loads((Path(__file__).parents[1] / 'data' / 'cards-catalog.json')
                             .read_text(encoding='utf-8'))['cards']
        self.assertTrue(any(aliases['狮子狗']['tag'] in card.get('tags', [])
                            for card in english if 'Rengar' in card.get('tags', [])))

    def test_21h_shortened_coordinated_and_legend_names(self):
        for question, expected in (
            ('灵鹭、增援和魔腾依次打出会怎样？', ('灵鹭', '增援', '魔腾')),
            ('打出增援后可以移动灵鹭吗？', ('增援', '灵鹭')),
            ('魔滕、灵鹫和增援的结算顺序？', ('魔滕', '灵鹫', '增援')),
            ('黄凯南的打出效果是什么？', ('凯南',)),
        ):
            with self.subTest(question=question):
                mentions = resolve_mentions(question)
                self.assertEqual(tuple(m['mention'] for m in mentions), expected)
                for m in mentions:
                    if m['mention'] in ('灵鹭', '魔滕', '灵鹫'):
                        self.assertEqual(m['status'], 'unknown')
                        self.assertTrue(m['candidates'])
        charm = next(m for m in resolve_mentions('对手使用魅惑后阿狸能否移动') if m['mention'] == '魅惑')
        self.assertEqual(charm['status'], 'unknown')
        self.assertTrue({'魅惑之灵', '魅惑妖术'} <= {c['title'] for c in charm['candidates']})
        ahri = next(m for m in resolve_mentions('阿狸的效果是什么') if m['mention'] == '阿狸')
        self.assertEqual(ahri['status'], 'ambiguous')
        self.assertIn('九尾妖狐', [c['title'] for c in ahri['candidates']])

    def test_21i_held_out_positions_connectors_and_single_character_coordinated_name(self):
        cases = (
            ('灵鹭在场时打出增援能减费吗？', {'灵鹭', '增援'}),
            ('先打出魔滕再打出灵鹫', {'魔滕', '灵鹫'}),
            ('先使用魔滕，然后召唤灵鹫，可以吗？', {'魔滕', '灵鹫'}),
            ('彗与金克丝同时移动时谁先结算？', {'彗', '金克丝'}),
            ('金克丝、彗的效果能同时触发吗？', {'金克丝', '彗'}),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                self.assertEqual({item['mention'] for item in resolve_mentions(question)}, expected)
        for question in ('打出一张单位牌需要几点法力？', '打出一张法术牌后可以响应吗？'):
            with self.subTest(question=question):
                self.assertEqual(resolve_mentions(question), [])

    def test_history_and_rules(self):
        self.assertEqual(resolve_mentions('它怎么结算'), [])
        for phrase in ('这张卡', '那张卡', '该卡', '刚才那张'):
            for suffix in ('怎么结算', '的效果如何'):
                with self.subTest(phrase=phrase, suffix=suffix):
                    explicit = resolve_mentions(phrase + suffix)[0]
                    self.assertEqual(explicit['status'], 'prompt_only')
                    self.assertEqual(explicit['interpretation'], '缺少历史指代')
        previous = {'title': '星界灵鹭', 'code': 'T-1'}
        self.assertEqual(resolve_mentions('它怎么结算', history=previous)[0]['candidates'], [previous])
        self.assertEqual(resolve_mentions('单位受到伤害后进入休眠状态', cards=[]), [])


if __name__ == '__main__':
    unittest.main()
