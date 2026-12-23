import re
import unittest

from qqbot import Bot
from referee import CitationAnswer, clean_model_markdown, valid_source_url


class CitationRenderingTests(unittest.IsolatedAsyncioTestCase):
    def make_bot(self, mode='markdown'):
        return Bot('mock-app', 'mock-secret', [], credentials={}, card_reply_mode=mode)

    async def capture(self, answer, key=('GROUP', 'group-id', 'message-id'), mode='markdown', reject_markdown=False, reject_urls=False, seq_offset=0):
        bot = self.make_bot(mode)
        payloads = []

        async def send(path, payload):
            record = dict(payload)
            payloads.append(record)
            if reject_markdown and payload.get('msg_type') == 2:
                record['_mock_rejected'] = True
                from qqbot import QQError
                raise QQError(400, 40034999)
            if reject_urls and 'https://' in payload.get('content', payload.get('markdown', {}).get('content', '')):
                record['_mock_rejected'] = True
                from qqbot import QQError
                raise QQError(400, 40054010)

        bot.send = send
        bot.interactions.append = lambda event: None
        await bot.send_citation_answer('/mock', answer, 'message-id', key, seq_offset=seq_offset)
        return payloads

    async def test_markdown_sources_and_duplicate_urls_preserve_each_number(self):
        answer = CitationAnswer('结论依据 [1] 和 [2]。', (
            {'n': 1, 'title': '规则 [424.1]', 'url': 'https://riftref.org/zh/424.1'},
            {'n': 2, 'title': 'FAQ', 'url': 'https://riftref.org/zh/424.1'},
        ))
        payloads = await self.capture(answer)
        markdown = '\n'.join(p['markdown']['content'] for p in payloads)
        self.assertIn('[来源](https://riftref.org/zh/424.1)', markdown)
        self.assertIn('[1] 规则 \\[424.1\\]', markdown)
        self.assertIn('[2] FAQ', markdown)
        self.assertEqual([p['msg_seq'] for p in payloads], sorted(set(p['msg_seq'] for p in payloads)))

    async def test_cjk_adjacent_citations_keep_matching_linked_source_rows(self):
        answer = CitationAnswer('控潮者卡面[1]，规则[2]，条款 811.1.d.3.a[3]。', (
            {'n': 1, 'title': '控潮者', 'url': 'https://riftref.org/zh/cards/?card=ogn-199-298'},
            {'n': 2, 'title': '规则', 'url': 'https://riftref.org/zh/rules/424.1'},
            {'n': 3, 'title': '规则 811.1.d.3.a', 'url': 'https://riftref.org/zh/rules/811.1.d.3.a'},
        ))
        payloads = await self.capture(answer)
        chunks = [payload['markdown']['content'] for payload in payloads]
        body = next(chunk for chunk in chunks if '控潮者卡面' in chunk)
        sources = '\\n'.join(chunk for chunk in chunks if '来源：' in chunk)
        self.assertIn('卡面[1]', body)
        self.assertIn('规则[2]', body)
        self.assertIn('811.1.d.3.a[3]', body)
        for number, url in ((1, 'https://riftref.org/zh/cards/?card=ogn-199-298'),
                            (2, 'https://riftref.org/zh/rules/424.1'),
                            (3, 'https://riftref.org/zh/rules/811.1.d.3.a')):
            self.assertRegex(sources, rf'(?m)^\[{number}\].*{re.escape(url)}')

    async def test_uncited_related_errata_is_not_displayed(self):
        answer = CitationAnswer('依据卡面 [1]。', (
            {'n': 1, 'title': '控潮者', 'url': 'https://riftref.org/zh/cards/?card=ogn-199-298'},
            {'n': 2, 'title': '控潮者勘误',
             'url': 'https://riftref.org/zh/errata/3c47ca0c5a5e66f4/',
             'related_errata': True},
        ))
        payloads = await self.capture(answer)
        content = '\\n'.join(payload['markdown']['content'] for payload in payloads)
        body = next(chunk for chunk in content.split('\\n') if '依据卡面' in chunk)
        self.assertIn('[1]', body)
        self.assertIn('[1] 控潮者 [来源](https://riftref.org/zh/cards/?card=ogn-199-298)', content)
        self.assertNotIn('[2]', content)
        self.assertNotIn('相关勘误（未在正文引用）', content)
        self.assertNotIn('https://riftref.org/zh/errata/3c47ca0c5a5e66f4/', content)

    async def test_unreferenced_and_untrusted_sources_are_not_linked(self):
        answer = CitationAnswer('只依据[1]。悬空[9]', (
            {'n': 1, 'title': '不可信', 'url': 'https://evil.example/path'},
            {'n': 2, 'title': '未引用', 'url': 'https://riftref.org/path'},
        ))
        payloads = await self.capture(answer)
        content = '\n'.join(p['markdown']['content'] for p in payloads)
        self.assertIn('缺少可用来源链接', content)
        self.assertNotIn('[1]', content)
        self.assertNotIn('evil.example', content)
        self.assertNotIn('[9]', content)
        self.assertNotIn('[2] 未引用', content)

    async def test_markdown_failure_falls_back_with_increasing_sequences_and_complete_url(self):
        answer = CitationAnswer('结论 [1]', ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/a'},))
        payloads = await self.capture(answer, reject_markdown=True)
        self.assertEqual(payloads[0]['msg_type'], 2)
        self.assertTrue(all(p['msg_type'] == 0 for p in payloads[1:]))
        seqs = [p['msg_seq'] for p in payloads]
        self.assertEqual(seqs, sorted(set(seqs)))
        self.assertTrue(any('https://riftref.org/a' in p['content'] for p in payloads[1:]))

    async def test_plain_url_rejection_keeps_body_then_notes_unavailable_link(self):
        answer = CitationAnswer('结论 [1]', ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/a'},))
        payloads = await self.capture(answer, reject_markdown=True, reject_urls=True)
        delivered = [p for p in payloads if not p.get('_mock_rejected')]
        self.assertIn('结论 [1]', delivered[0].get('content', ''))
        self.assertTrue(any('（引用 [1] 的链接无法发送）' in p.get('content', '')
                            for p in delivered))
        self.assertFalse(any('https://' in p.get('content', '') for p in delivered))
        self.assertLess(delivered[0]['msg_seq'],
                        max(p['msg_seq'] for p in delivered))

    async def test_truncated_citation_answer_keeps_uncertainty_notice_last(self):
        from qqbot import SEMANTIC_UNCERTAINTY_NOTICE
        answer = CitationAnswer('结论依据 [1]。\n' + ('很长的规则正文。' * 1200) +
            '\n\n' + SEMANTIC_UNCERTAINTY_NOTICE, (
                {'n': 1, 'title': '规则 424.1', 'url': 'https://riftref.org/zh/rules/424.1'},))
        payloads = await self.capture(answer)
        rendered = [payload.get('markdown', {}).get('content', payload.get('content', ''))
                    for payload in payloads]
        self.assertTrue(rendered[-1].startswith('来源：'))
        self.assertTrue(rendered[-2].endswith(SEMANTIC_UNCERTAINTY_NOTICE))
        self.assertIn('（已截断）', '\n'.join(rendered))
        self.assertIn('https://riftref.org/zh/rules/424.1', '\n'.join(rendered))

    async def test_long_answer_keeps_sources_under_markdown_and_text_fallbacks(self):
        url = 'https://riftref.org/zh/rules/424.1'
        answer = CitationAnswer('结论依据 [1]、[3]、[4]。\n' + ('很长的规则正文。' * 900), (
            {'n': 1, 'title': '规则 424.1', 'url': url},
            {'n': 3, 'title': '卡牌 金克丝', 'url': ''},
            {'n': 4, 'title': '同一来源', 'url': url},
        ))
        scenarios = (
            ('markdown', False, False),
            ('markdown', True, False),
            ('markdown', True, True),
        )
        for scene, key, limit in (
            ('group', ('GROUP', 'g', 'm'), 5),
            ('c2c', ('C2C_MESSAGE', 'u', 'm'), 4),
        ):
            for mode, reject_markdown, reject_urls in scenarios:
                with self.subTest(scene=scene, mode=mode, reject_markdown=reject_markdown,
                                  reject_urls=reject_urls):
                    payloads = await self.capture(answer, key=key,
                        reject_markdown=reject_markdown, reject_urls=reject_urls)
                    self.assertLessEqual(len(payloads), limit)
                    seqs = [payload['msg_seq'] for payload in payloads]
                    self.assertEqual(seqs, list(range(1, len(seqs) + 1)))
                    delivered = [payload for payload in payloads if not payload.get('_mock_rejected')]
                    rendered = [payload.get('markdown', {}).get('content', payload.get('content', ''))
                                for payload in delivered]
                    self.assertTrue(rendered)
                    attempted_first = payloads[0].get('markdown', {}).get('content', payloads[0].get('content', ''))
                    self.assertGreater(len(attempted_first.encode('utf-8')), 100)
                    if not reject_urls:
                        self.assertTrue(any('来源' in chunk for chunk in rendered))
                    source_parts = []
                    body_parts = []
                    for chunk in rendered:
                        if '结论依据' in chunk or '很长的规则正文' in chunk or '引用来源链接无法发送' in chunk:
                            body_parts.append(chunk)
                        else:
                            source_parts.append(chunk)
                    body_text = '\n'.join(body_parts)
                    source_text = '\n'.join(source_parts)
                    body_refs = set(re.findall(r'(?<![!\w])\[(\d+)\]', body_text))
                    source_refs = set(re.findall(r'(?m)^\[(\d+)\]', source_text))
                    # The link-less source is dropped and the rest are renumbered 1, 2.
                    self.assertNotIn('、、', body_text)
                    self.assertNotIn('金克丝', source_text)
                    if reject_urls:
                        self.assertEqual(body_refs, {'1', '2'})
                        self.assertIn('（引用 [1]、[2] 的链接无法发送）', source_text)
                        self.assertNotIn('https://', '\n'.join(rendered))
                    else:
                        self.assertEqual(body_refs, {'1', '2'})
                        self.assertEqual(source_refs, body_refs)
                        source_by_number = {match.group(1): match.group(2)
                            for match in re.finditer(r'(?m)^\[(\d+)\].*?(https://riftref.org/\S+)', source_text)}
                        self.assertEqual(set(source_by_number), body_refs)
                        self.assertTrue(all(url.startswith('https://riftref.org/')
                                            for url in source_by_number.values()))
                    self.assertIn('（已截断）', body_text)
                    self.assertEqual(source_text.count(url), 2 if not reject_urls else 0)
                    if not reject_urls and reject_markdown:
                        self.assertIn(f'[1] 规则 424.1 {url}', source_text)
                        self.assertIn(f'[2] 同一来源 {url}', source_text)
                    elif not reject_urls:
                        self.assertIn(f'[1] 规则 424.1 [来源]({url})', source_text)
                        self.assertIn(f'[2] 同一来源 [来源]({url})', source_text)
                    delivered_url_count = sum(
                        payload.get('content', payload.get('markdown', {}).get('content', '')).count(url)
                        for payload in delivered)
                    self.assertGreaterEqual(delivered_url_count, 2 if not reject_urls else 0)
                    if reject_urls:
                        self.assertEqual(delivered_url_count, 0)

    async def test_private_interaction_and_c2c_keep_message_budget(self):
        answer = CitationAnswer('正文 [1]。' * 3000, ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/a'},))
        for key, limit in ((('GROUP_INTERACTION', 'g', 'e'), 3), (('C2C_MESSAGE', 'u', 'm'), 4)):
            payloads = await self.capture(answer, key=key)
            seqs = [p['msg_seq'] for p in payloads]
            self.assertLessEqual(len(payloads), limit)
            self.assertEqual(seqs, sorted(set(seqs)))
            rendered = '\n'.join(p.get('markdown', {}).get('content', p.get('content', '')) for p in payloads)
            self.assertIn('（已截断）', rendered)
            self.assertIn('[1]', rendered)

    async def test_display_cap_does_not_mutate_answer_references(self):
        refs = tuple({'n': number, 'title': f'规则 {number}',
                      'url': f'https://riftref.org/zh/rules/{number}'}
                     for number in range(1, 20))
        body = ('结论：完整执行该结算项目。' +
                ''.join(f'依据{number}[{number}]。' for number in range(1, 20)))
        answer = CitationAnswer(body, refs)
        payloads = await self.capture(answer)
        self.assertEqual(len(answer.references), 19)
        self.assertEqual([ref['n'] for ref in answer.references], list(range(1, 20)))
        sources = next(p['markdown']['content'] for p in payloads
                       if '来源：' in p['markdown']['content'])
        self.assertEqual(len(re.findall(r'(?m)^\[(\d+)\]', sources)), 5)
        self.assertIn('另有 14 条引用来源未列出', sources)
        text = '\n'.join(p['markdown']['content'] for p in payloads)
        self.assertIn('结论：完整执行该结算项目。', text)
        self.assertNotIn('（无回复内容）', text)

    async def test_source_display_caps_at_five_cards_then_rules(self):
        refs = []
        for number in range(1, 12):
            if number in (6, 7, 8):
                refs.append({'n': number, 'title': f'卡牌{number}',
                             'url': f'https://riftref.org/zh/cards/?card=c{number}'})
            elif number in (1, 2, 3):
                refs.append({'n': number, 'title': f'规则 {number}.1',
                             'url': f'https://riftref.org/zh/rules/{number}.1'})
            else:
                refs.append({'n': number, 'title': f'FAQ {number}',
                             'url': f'https://riftref.org/zh/faq/{number}'})
        body = '结论。' + ''.join(f'依据{number}[{number}]。' for number in range(1, 12))
        payloads = await self.capture(CitationAnswer(body, tuple(refs)))
        sources = next(p['markdown']['content'] for p in payloads
                       if '来源：' in p['markdown']['content'])
        rows = re.findall(r'(?m)^\[(\d+)\]', sources)
        self.assertEqual(rows, ['6', '7', '8', '1', '2'])
        self.assertIn('另有 6 条引用来源未列出', sources)
        self.assertNotIn('https://riftref.org/zh/faq/4', sources)
        # Hidden rows keep their body citations without claiming a bad link.
        self.assertNotIn('部分引用缺少可用来源链接', '\n'.join(
            p['markdown']['content'] for p in payloads))

    async def test_source_display_cards_first_with_19_sources(self):
        refs = []
        for number in range(1, 20):
            if number >= 16:
                refs.append({'n': number, 'title': f'卡牌{number}',
                             'url': f'https://riftref.org/zh/cards/?card=c{number}'})
            else:
                refs.append({'n': number, 'title': f'规则 {number}',
                             'url': f'https://riftref.org/zh/rules/{number}'})
        body = '结论。' + ''.join(f'依据{number}[{number}]。' for number in range(1, 20))
        payloads = await self.capture(CitationAnswer(body, tuple(refs)))
        sources = next(p['markdown']['content'] for p in payloads
                       if '来源：' in p['markdown']['content'])
        rows = re.findall(r'(?m)^\[(\d+)\]', sources)
        self.assertEqual(rows, ['16', '17', '18', '19', '1'])
        self.assertIn('另有 14 条引用来源未列出', sources)

    async def test_large_source_sets_keep_conclusion_and_one_source_message(self):
        for total in (5, 12, 18, 22, 30, 60):
            refs = tuple({'n': number, 'title': f'规则 811.1.d.{number}',
                          'url': f'https://riftref.org/zh/pages/rule-{number}'}
                         for number in range(1, total + 1))
            body = ('结论：护驾打出时需要控制盖牌战场。' +
                    ''.join(f'依据{number}[{number}]。' for number in range(1, total + 1)))
            for scene, key, limit, offset in (
                ('group', ('GROUP', 'g', 'm'), 5, 0),
                ('c2c', ('C2C_MESSAGE', 'u', 'm'), 4, 1),
                ('interaction', ('GROUP_INTERACTION', 'g', 'e'), 3, 0),
            ):
                with self.subTest(total=total, scene=scene):
                    payloads = await self.capture(
                        CitationAnswer(body, refs), key=key, seq_offset=offset)
                    self.assertLessEqual(len(payloads), limit)
                    rendered = [p.get('markdown', {}).get('content', p.get('content'))
                                for p in payloads]
                    text = '\n'.join(rendered)
                    self.assertNotIn('（无回复内容）', text)
                    self.assertIn('结论：护驾打出时需要控制盖牌战场。', text)
                    source_chunks = [chunk for chunk in rendered if chunk.startswith('来源：')]
                    self.assertEqual(len(source_chunks), 1)
                    rows = re.findall(r'(?m)^\[(\d+)\]', source_chunks[0])
                    self.assertEqual(len(rows), min(total, 5))
                    if total > 5:
                        self.assertIn(f'另有 {total - 5} 条引用来源未列出', source_chunks[0])
                    else:
                        self.assertNotIn('另有', source_chunks[0])
                    body_text = '\n'.join(chunk for chunk in rendered
                                          if chunk not in source_chunks)
                    self.assertIn('结论：护驾打出时需要控制盖牌战场。', body_text)
                    self.assertNotIn('（已截断）', body_text)

    async def test_fewer_than_five_sources_show_actual_count_without_padding(self):
        answer = CitationAnswer('依据 [1] 和 [2]。', (
            {'n': 1, 'title': '控潮者', 'url': 'https://riftref.org/zh/cards/?card=ogn-199-298'},
            {'n': 2, 'title': '规则 424.1', 'url': 'https://riftref.org/zh/rules/424.1'},
            {'n': 3, 'title': '控潮者勘误', 'url': 'https://riftref.org/zh/errata/x/',
             'related_errata': True},
        ))
        payloads = await self.capture(answer)
        sources = next(p['markdown']['content'] for p in payloads
                       if '来源：' in p['markdown']['content'])
        rows = re.findall(r'(?m)^\[(\d+)\]', sources)
        self.assertEqual(rows, ['1', '2'])
        self.assertNotIn('另有', sources)
        self.assertNotIn('相关勘误（未在正文引用）', sources)
        self.assertNotIn('https://riftref.org/zh/errata/x/', sources)

    async def test_source_rows_keep_full_titles_in_markdown_and_plain_fallback(self):
        long_title = '规则 811.1.d.3.a（《符文战场：英雄联盟对战卡牌》核心规则（10.16生效））'
        url = 'https://riftref.org/zh/rules/811.1.d.3.a'
        answer = CitationAnswer('依据 [1]。', ({'n': 1, 'title': long_title, 'url': url},))
        payloads = await self.capture(answer)
        sources = next(p['markdown']['content'] for p in payloads
                       if '来源：' in p['markdown']['content'])
        self.assertIn(f'[1] {long_title} [来源]({url})', sources)
        payloads = await self.capture(answer, reject_markdown=True)
        delivered = [p['content'] for p in payloads
                     if p.get('msg_type') == 0 and not p.get('_mock_rejected')]
        self.assertTrue(any(f'[1] {long_title} {url}' in chunk for chunk in delivered))

    async def test_long_body_keeps_first_paragraph_when_sources_fill_slots(self):
        conclusion = '结论：' + '护驾需要控制盖牌战场，' * 40 + '。'
        body = conclusion + '\n\n' + ('后续说明。' * 2000)
        refs = tuple({'n': number, 'title': f'规则 {number}',
                      'url': f'https://riftref.org/zh/rules/{number}'}
                     for number in range(1, 13))
        body += ''.join(f'[{number}]' for number in range(1, 13))
        for scene, key, limit, offset in (
            ('group', ('GROUP', 'g', 'm'), 5, 0),
            ('c2c', ('C2C_MESSAGE', 'u', 'm'), 4, 1),
            ('interaction', ('GROUP_INTERACTION', 'g', 'e'), 3, 0),
        ):
            with self.subTest(scene=scene):
                payloads = await self.capture(
                    CitationAnswer(body, refs), key=key, seq_offset=offset)
                self.assertLessEqual(len(payloads), limit)
                rendered = [p.get('markdown', {}).get('content', p.get('content'))
                            for p in payloads]
                text = '\n'.join(rendered)
                self.assertNotIn('（无回复内容）', text)
                self.assertIn(conclusion, text)
                self.assertIn('（已截断）', text)

    async def test_split_mode_uses_plain_text_with_full_source_url(self):
        answer = CitationAnswer('结论 [1]', ({'n': 1, 'title': '规则', 'url': 'https://riftref.org/a'},))
        payloads = await self.capture(answer, mode='split')
        self.assertTrue(payloads)
        self.assertTrue(all(p['msg_type'] == 0 for p in payloads))
        self.assertTrue(any('https://riftref.org/a' in p['content'] for p in payloads))

    async def test_lists_and_ranges_match_available_sources_in_all_fallbacks(self):
        answer = CitationAnswer('依据[1, 2, 9]及[2-4]，无效[8-7]。', (
            {'n': 1, 'title': '一', 'url': 'https://riftref.org/a'},
            {'n': 2, 'title': '二', 'url': 'https://riftref.org/b'},
            {'n': 3, 'title': '三', 'url': ''},
            {'n': 4, 'title': '四', 'url': 'https://riftref.org/d'},
        ))
        for reject_markdown, reject_urls in ((False, False), (True, False), (True, True)):
            with self.subTest(reject_markdown=reject_markdown, reject_urls=reject_urls):
                payloads = await self.capture(answer, reject_markdown=reject_markdown, reject_urls=reject_urls)
                delivered = [p.get('content', p.get('markdown', {}).get('content', ''))
                             for p in payloads if not p.get('_mock_rejected')]
                text = '\n'.join(delivered)
                self.assertNotIn('[9]', text)
                self.assertNotIn('三', text)
                self.assertNotIn('[8-7]', text)
                if not reject_urls:
                    for number, title in ((1, '一'), (2, '二'), (3, '四')):
                        self.assertIn(f'[{number}] {title} ', text)
                if reject_urls:
                    self.assertFalse(any('https://' in chunk for chunk in delivered))
                    self.assertTrue(any('的链接无法发送' in chunk for chunk in delivered))
                    body = next(chunk for chunk in delivered if '依据' in chunk)
                    self.assertIn('[1][2]', body)
                    self.assertIn('[2][3]', body)
                else:
                    body = next(chunk for chunk in delivered if '依据' in chunk)
                    self.assertIn('[1][2]', body)
                    self.assertIn('[2][3]', body)
                    for number in (1, 2, 3):
                        self.assertRegex(text, rf'(?m)^\[{number}\].*https://riftref\.org/')

    def test_report_extracts_markdown_and_plain_urls(self):
        from scripts.live_model_check import source_urls_from_sent
        text = '[1] 规则 [来源](https://riftref.org/a)\n[2] 规则 https://riftref.org/b'
        self.assertEqual(source_urls_from_sent(text), ['https://riftref.org/a', 'https://riftref.org/b'])

    def test_report_quote_check_normalizes_punctuation_and_whitespace(self):
        from scripts.live_model_check import card_text_unsupported
        evidence = '当我进攻或防守时，对此处的所有敌方单位各造成等同于我战力的伤害。 我无法造成战斗伤害。'
        quote = evidence.replace('。 ', '。')
        self.assertEqual(card_text_unsupported('卡面“' + quote + '”', evidence), [])
        self.assertEqual(card_text_unsupported('卡面“抽三张牌”', '抽两张牌'), ['抽三张牌'])

    def test_source_url_allowlist_and_model_markup_cleanup(self):
        self.assertTrue(valid_source_url('https://riftref.org/zh/424.1'))
        for url in ('http://riftref.org/a', 'https://sub.riftref.org/a',
                    'https://riftref.org/a (b)', 'https://user@riftref.org/a',
                    'https://openrift.app/a|b'):
            self.assertFalse(valid_source_url(url), url)
        cleaned = clean_model_markdown('[恶意](javascript:alert(1)) ![图](https://evil/image) <b>x</b> @all <qqbot-at-user id="1"> https://evil.example/x')
        self.assertNotIn('javascript:', cleaned)
        self.assertNotIn('https://evil', cleaned)
        self.assertNotIn('<b>', cleaned)
        self.assertNotIn('<qqbot-', cleaned)
        self.assertIn('＠all', cleaned)


if __name__ == '__main__':
    unittest.main()
