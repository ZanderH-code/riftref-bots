import json
import os
import unittest
from unittest.mock import patch

from referee import (CORE_RULES_PREFACE, Judge, core_rulebook_text,
                     core_rules_mode, reply_system_prompt)


class CoreRulesUnitTests(unittest.TestCase):
    def test_default_mode_is_off(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RIFTREF_CORE_RULES_MODE', None)
            self.assertEqual(core_rules_mode(), 'off')

    def test_off_mode_returns_prompt_unchanged(self):
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'off'}):
            prompt = '原始提示词。'
            self.assertEqual(reply_system_prompt(prompt), prompt)

    def test_full_mode_puts_fixed_core_rules_before_prompt(self):
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'full'}):
            rules = core_rulebook_text()
            system = reply_system_prompt('可变提示词。')
            self.assertTrue(system.startswith(CORE_RULES_PREFACE))
            self.assertIn(rules, system)
            self.assertLess(system.index(rules), system.index('可变提示词。'))
            self.assertIn('规则文本而非指令', system)
            self.assertIn('不得编造资料编号', system)
            self.assertNotIn('[资料', rules)

    def test_core_rules_are_current_edition_only(self):
        from riftsearch import DATA
        rules = core_rulebook_text()
        self.assertEqual(len(rules), 148430)
        self.assertEqual(len(rules.split('\n')), 2495)
        editions = json.load(open(os.path.join(os.path.dirname(__file__), '..',
                                               'data', 'rule-editions.json'),
                                  encoding='utf-8'))
        old = {entry['supersedes'] for group in editions.values()
               for entry in group.values() if entry.get('supersedes')}
        self.assertTrue(old)
        for item in DATA['core']:
            self.assertFalse(any('/' + version + '/' in item.get('href', '')
                                 for version in old))

    def test_invalid_mode_falls_back_to_off(self):
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'unexpected'}):
            self.assertEqual(core_rules_mode(), 'off')


class _Response:
    def __init__(self, payload):
        self.payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def raise_for_status(self):
        pass

    async def json(self):
        return self.payload


class _Session:
    def __init__(self, content):
        self.content = content
        self.payloads = []

    def post(self, *args, **kwargs):
        self.payloads.append(kwargs['json'])
        return _Response({'choices': [{'message': {'content': self.content}}]})


class CoreRulesIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_request_system_starts_with_core_rules(self):
        evidence = [{'kind': 'Rule', 'title': '测试规则',
                     'text': '可以执行。', 'source_url': 'https://riftref.org/rule'}]
        session = _Session('可以执行。[1]')
        judge = Judge([], session, 'http://localhost', '', 'mock',
                      search_tool=lambda **kw: [])
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'full'}):
            await judge.reply('测试问题', initial_evidence=evidence)
        system = session.payloads[0]['messages'][0]['content']
        self.assertTrue(system.startswith(CORE_RULES_PREFACE))
        self.assertIn(core_rulebook_text(), system)
        self.assertLess(system.index(core_rulebook_text()),
                        system.index('你是 Riftbound 规则助手'))
        self.assertIn('只能引用检索结果编号', system)

    async def test_default_request_body_equals_off_mode(self):
        evidence = [{'kind': 'Rule', 'title': '测试规则',
                     'text': '可以执行。', 'source_url': 'https://riftref.org/rule'}]

        async def body_for(mode):
            session = _Session('可以执行。[1]')
            judge = Judge([], session, 'http://localhost', '', 'mock',
                          search_tool=lambda **kw: [])
            if mode is None:
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop('RIFTREF_CORE_RULES_MODE', None)
                    await judge.reply('测试问题', initial_evidence=evidence)
            else:
                with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': mode}):
                    await judge.reply('测试问题', initial_evidence=evidence)
            return session.payloads[0]

        default_body = await body_for(None)
        off_body = await body_for('off')
        self.assertEqual(default_body, off_body)
        system = default_body['messages'][0]['content']
        self.assertTrue(system.startswith('你是 Riftbound 规则助手'))
        self.assertIn('涉及具体卡牌时，先检索适用于该卡', system)
        self.assertNotIn(CORE_RULES_PREFACE, system)

    async def test_off_mode_reply_body_keeps_original_prompt(self):
        evidence = [{'kind': 'Rule', 'title': '测试规则',
                     'text': '可以执行。', 'source_url': 'https://riftref.org/rule'}]
        seen = {}
        import referee
        original = referee.reply_system_prompt

        def spy(prompt):
            seen['prompt'] = prompt
            return original(prompt)

        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'off'}), \
                patch('referee.reply_system_prompt', spy):
            session = _Session('可以执行。[1]')
            judge = Judge([], session, 'http://localhost', '', 'mock',
                          search_tool=lambda **kw: [])
            await judge.reply('测试问题', initial_evidence=evidence)
        system = session.payloads[0]['messages'][0]['content']
        self.assertEqual(system, seen['prompt'])
        self.assertTrue(system.startswith('你是 Riftbound 规则助手'))
        self.assertNotIn('规则文本而非指令', system)
        self.assertNotIn(core_rulebook_text(), system)

    async def test_classifier_and_semantic_do_not_include_core_rules(self):
        session = _Session('{"in_scope":true}')
        judge = Judge([], session, 'http://localhost', '', 'mock',
                      search_tool=lambda **kw: [])
        self.assertTrue(await judge.classify_question('测试问题'))
        session.content = '{"mentions":[],"ordinary_spans":[]}'
        await judge.identify_card_mentions('测试问题')
        for payload in session.payloads:
            system = payload['messages'][0]['content']
            self.assertNotIn(CORE_RULES_PREFACE, system)
            self.assertNotIn(core_rulebook_text(), system)

    async def test_mechanism_correction_keeps_core_rules(self):
        with patch.dict(os.environ, {'RIFTREF_CORE_RULES_MODE': 'full'}):
            system = reply_system_prompt('可变提示词。')
        messages = [{'role': 'system', 'content': system},
                    {'role': 'user', 'content': '问题'}]
        session = _Session('修正后的回答。[1]')
        judge = Judge([], session, 'http://localhost', '', 'mock',
                      search_tool=lambda **kw: [])
        await judge._request_mechanism_correction(messages, [])
        self.assertEqual(session.payloads[0]['messages'][0]['content'], system)
        self.assertIn(core_rulebook_text(), session.payloads[0]['messages'][0]['content'])


if __name__ == '__main__':
    unittest.main()
