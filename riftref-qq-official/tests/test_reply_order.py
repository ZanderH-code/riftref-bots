import re
import unittest

from qqbot import Bot, SEMANTIC_UNCERTAINTY_NOTICE
from referee import CitationAnswer


class ReplyOrderTests(unittest.IsolatedAsyncioTestCase):
    def make_bot(self):
        return Bot('mock-app', 'mock-secret', [], credentials={},
                   card_reply_mode='markdown')

    async def capture(self, answer, key=('GROUP', 'group-id', 'message-id'),
                      seq_offset=0):
        bot = self.make_bot()
        payloads = []

        async def send(path, payload):
            payloads.append(dict(payload))

        bot.send = send
        bot.interactions.append = lambda event: None
        await bot.send_citation_answer('/mock', answer, 'message-id', key,
                                       seq_offset=seq_offset)
        return payloads

    @staticmethod
    def rendered(payloads):
        return [payload.get('markdown', {}).get('content',
                                                payload.get('content', ''))
                for payload in payloads]

    @staticmethod
    def source_chunks(payloads):
        return [chunk for chunk in ReplyOrderTests.rendered(payloads)
                if chunk.startswith('来源：')]

    async def test_single_body_then_source_for_all_reply_limits(self):
        answer = CitationAnswer('结论 [1]。', (
            {'n': 1, 'title': '规则 424.1',
             'url': 'https://riftref.org/zh/rules/424.1'},))
        for key, limit in ((('GROUP', 'g', 'm'), 5),
                           (('C2C_MESSAGE', 'u', 'm'), 4),
                           (('GROUP_INTERACTION', 'g', 'e'), 3)):
            with self.subTest(key=key[0]):
                payloads = await self.capture(answer, key=key)
                rendered = self.rendered(payloads)
                self.assertLessEqual(len(payloads), limit)
                self.assertIn('结论 [1]', rendered[0])
                self.assertNotIn('来源：', rendered[0])
                self.assertTrue(rendered[-1].startswith('来源：'))

    async def test_long_body_sources_only_in_last_message(self):
        answer = CitationAnswer('结论 [1]。\n' + ('很长的规则正文。' * 900), (
            {'n': 1, 'title': '规则 424.1',
             'url': 'https://riftref.org/zh/rules/424.1'},))
        payloads = await self.capture(answer)
        rendered = self.rendered(payloads)
        self.assertGreater(len(rendered), 1)
        self.assertTrue(rendered[-1].startswith('来源：'))
        for chunk in rendered[:-1]:
            self.assertNotIn('来源：', chunk)

    async def test_truncation_notice_is_at_end_of_last_body_chunk(self):
        answer = CitationAnswer(
            '结论依据 [1]。\n' + ('很长的规则正文。' * 1200) + '\n\n' +
            SEMANTIC_UNCERTAINTY_NOTICE,
            ({'n': 1, 'title': '规则 424.1',
              'url': 'https://riftref.org/zh/rules/424.1'},))
        payloads = await self.capture(answer)
        rendered = self.rendered(payloads)
        self.assertTrue(rendered[-1].startswith('来源：'))
        body_chunks = rendered[:-1]
        self.assertTrue(body_chunks[-1].endswith(SEMANTIC_UNCERTAINTY_NOTICE))
        self.assertIn('（已截断）', '\n'.join(body_chunks))

    async def test_sequences_continue_after_announce_and_queue_and_stay_in_budget(self):
        answer = CitationAnswer('结论 [1]。\n' + ('很长的规则正文。' * 900), (
            {'n': 1, 'title': '规则 424.1',
             'url': 'https://riftref.org/zh/rules/424.1'},))
        payloads = await self.capture(answer, seq_offset=2)
        seqs = [payload['msg_seq'] for payload in payloads]
        self.assertEqual(seqs, list(range(3, 3 + len(seqs))))
        self.assertLessEqual(max(seqs), 5)

    async def test_no_sources_keeps_single_body(self):
        answer = CitationAnswer('只有正文，没有引用。', ())
        payloads = await self.capture(answer)
        self.assertEqual(len(payloads), 1)
        self.assertIn('只有正文', self.rendered(payloads)[0])
        self.assertNotIn('来源：', self.rendered(payloads)[0])

    async def test_failure_answer_body_then_reference_sources(self):
        answer = CitationAnswer(
            '模型服务暂时不可用，请稍后重试。\n\n参考资料：[1][2]',
            ({'n': 1, 'title': '规则 424.1',
              'url': 'https://riftref.org/zh/rules/424.1'},
             {'n': 2, 'title': 'FAQ',
              'url': 'https://riftref.org/zh/faq/1'}))
        payloads = await self.capture(answer)
        rendered = self.rendered(payloads)
        self.assertIn('模型服务暂时不可用', rendered[0])
        self.assertNotIn('来源：', rendered[0])
        self.assertTrue(rendered[-1].startswith('来源：'))
        self.assertIn('[1]', rendered[-1])

    async def test_english_answer_uses_same_body_then_source_order(self):
        answer = CitationAnswer('Yes, it can be played [1].', (
            {'n': 1, 'title': 'Rule 424.1',
             'url': 'https://riftref.org/zh/rules/424.1'},))
        payloads = await self.capture(answer)
        rendered = self.rendered(payloads)
        self.assertIn('Yes, it can be played', rendered[0])
        self.assertTrue(rendered[-1].startswith('来源：'))

    async def test_source_message_format_and_byte_cap(self):
        refs = tuple({'n': number, 'title': f'规则 {number}',
                      'url': f'https://riftref.org/zh/rules/{number}'}
                     for number in range(1, 8))
        answer = CitationAnswer(
            '结论。' + ''.join(f'依据{number}[{number}]。' for number in range(1, 8)),
            refs)
        payloads = await self.capture(answer)
        source = self.source_chunks(payloads)
        self.assertEqual(len(source), 1)
        self.assertLessEqual(len(source[0].encode('utf-8')), 1550)
        rows = re.findall(r'(?m)^\[(\d+)\] (.+?) \[来源\]\((https://\S+)\)$',
                          source[0])
        self.assertEqual(len(rows), 5)
        self.assertIn('另有 2 条引用来源未列出', source[0])


if __name__ == '__main__':
    unittest.main()
