import unittest
from refresh_sources import catalog_entries, index_links


class RefreshTests(unittest.TestCase):
    def test_catalog_preserves_printed_text_and_code(self):
        data = {'cards': {'c': {'name': 'Annie, Fiery', 'slug':'annie-fiery', 'types':['unit'], 'domains':['fury']}}, 'printings': {'p': {'cardId':'c', 'language':'EN', 'publicCode':'OGS-001/024', 'printedRulesText':'Deal 1 damage.', 'canonicalRank':1}}}
        result = catalog_entries(data, '2026-11-04')
        self.assertEqual(len(result), 1)
        self.assertIn('Deal 1 damage.', result[0]['text'])
        self.assertIn('OGS-001/024', result[0]['keywords'])
        self.assertEqual(result[0]['url'], 'https://openrift.app/cards/annie-fiery')

    def test_chinese_printings_are_searchable_with_english_card(self):
        from referee import search
        data = {'cards': {'c': {'name': 'Teemo, Scout', 'slug': 'teemo'}}, 'printings': {
            'en': {'cardId': 'c', 'language': 'EN', 'printedRulesText': 'English rules'},
            'sc': {'cardId': 'c', 'language': 'SC', 'printedName': '提莫, 斥候', 'printedRulesText': '中文规则', 'publicCode': 'FND-196/298'},
        }}
        entries = catalog_entries(data, '2026-11-04')
        self.assertEqual(search('提莫, 斥候', entries), entries)
        self.assertEqual(search('FND-196/298', entries), entries)
        self.assertIn('中文规则', entries[0]['text'])
        self.assertIn('English rules', entries[0]['text'])

    def test_index_selects_document_links(self):
        html = '<a href="/faq/">Index</a><a href="/faq/origins/">FAQ</a><a href="https://evil.test/faq/other/">bad</a>'
        self.assertEqual(index_links(html, 'faq'), ['https://riftref.org/faq/origins/'])
