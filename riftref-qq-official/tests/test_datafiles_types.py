import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ('cards-catalog.json', 'cards-catalog.zh-CN.json', 'site-search.en.json',
         'site-search.zh-CN.json', 'rule-editions.json')


def m_none(data):
    pass


def m_edition_inner(data):
    key = next(iter(data['rule-editions.json']['zh-CN']))
    data['rule-editions.json']['zh-CN'][key] = 'oops'


def m_item_text_int(data):
    data['site-search.zh-CN.json']['items'][0]['text'] = 123
    for item in data['site-search.zh-CN.json']['items']:
        if item.get('kind') == 'Rule':
            item['text'] = 456


def m_card_name_int(data):
    data['cards-catalog.zh-CN.json']['cards'][0]['name'] = 7


def m_card_id_nonnum(data):
    data['cards-catalog.zh-CN.json']['cards'][0]['id'] = 'abc'


def m_tags_missing(data):
    for card in data['cards-catalog.zh-CN.json']['cards']:
        card.pop('tags', None)


def m_kind_list(data):
    data['site-search.zh-CN.json']['items'][0]['kind'] = ['Rule']


def m_parent_title_int(data):
    for item in data['site-search.zh-CN.json']['items']:
        if item.get('kind') == 'Rule':
            item['parentTitle'] = 1


MUTATIONS = (
    (m_none, 'external'),
    (m_edition_inner, 'builtin'),
    (m_item_text_int, 'builtin'),
    (m_card_name_int, 'builtin'),
    (m_card_id_nonnum, 'builtin'),
    (m_tags_missing, 'builtin'),
    (m_kind_list, 'builtin'),
    (m_parent_title_int, 'builtin'),
)


class DataTypeFaultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = {name: json.loads((ROOT / 'data' / name).read_text(encoding='utf-8'))
                    for name in FILES}

    def health(self, directory, status_file):
        env = os.environ.copy()
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['RIFTREF_DATA_DIR'] = str(directory)
        env['RIFTREF_STATUS_FILE'] = str(status_file)
        result = subprocess.run([sys.executable, 'qqbot.py', '--health'], cwd=ROOT,
                                env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_mutations(self):
        with tempfile.TemporaryDirectory() as temporary:
            base_path = Path(temporary)
            for mutation, expected in MUTATIONS:
                with self.subTest(mutation=mutation.__name__):
                    data = json.loads(json.dumps(self.base))
                    mutation(data)
                    directory = base_path / mutation.__name__
                    directory.mkdir()
                    for name in FILES:
                        (directory / name).write_text(
                            json.dumps(data[name], ensure_ascii=False), encoding='utf-8')
                    payload = self.health(directory, base_path / 'nostate.json')
                    self.assertTrue(payload['healthy'])
                    self.assertEqual(payload['data_source'], expected)
                    if expected == 'external':
                        self.assertEqual(payload['data_revision'], mutation.__name__)
                    else:
                        self.assertEqual(payload['data_revision'], 'data')


if __name__ == '__main__':
    unittest.main()
