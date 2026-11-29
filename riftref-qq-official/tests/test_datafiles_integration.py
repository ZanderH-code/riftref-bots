import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKER = 'TEST-0001/测试标记卡'
FILES = ('cards-catalog.json', 'cards-catalog.zh-CN.json', 'site-search.en.json',
         'site-search.zh-CN.json', 'rule-editions.json')


def copy_files(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copyfile(ROOT / 'data' / name, destination / name)


def add_marker(directory):
    path = directory / 'cards-catalog.zh-CN.json'
    payload = json.loads(path.read_text(encoding='utf-8'))
    card = dict(payload['cards'][0])
    card.update({'id': MARKER, 'name': '测试标记卡',
                 'localizedBaseName': '测试标记卡', 'publicCode': 'TEST-0001/298'})
    payload['cards'].append(card)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def load_both(data_dir):
    env = os.environ.copy()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env['RIFTREF_DATA_DIR'] = str(data_dir)
    code = (
        "import json,datafiles,riftsearch,card_mentions\n"
        "d=datafiles.load_dataset()\n"
        "print(json.dumps({"
        "'kind':d['source']['kind'],'revision':d['source']['revision'],"
        "'fallback':d['source']['fallback_reason'],"
        f"'rift_marker':any(c.get('id')=={MARKER!r} for c in riftsearch.DATA['cards']),"
        f"'mentions_marker':any(c.get('id')=={MARKER!r} for c in card_mentions._DEFAULT_CARDS),"
        "'same_cards':riftsearch.DATA['cards'] is card_mentions._DEFAULT_CARDS,"
        "'cards':len(riftsearch.DATA['cards'])},ensure_ascii=False))\n"
    )
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


class DatafilesIntegrationTests(unittest.TestCase):
    def test_external_data_is_shared_by_both_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'r1'
            copy_files(directory)
            add_marker(directory)
            result = load_both(directory)
        self.assertEqual(result['kind'], 'external')
        self.assertEqual(result['revision'], 'r1')
        self.assertIsNone(result['fallback'])
        self.assertTrue(result['rift_marker'])
        self.assertTrue(result['mentions_marker'])
        self.assertTrue(result['same_cards'])
        self.assertEqual(result['cards'], 1511)

    def test_broken_external_data_falls_back_in_both_modules(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'r1'
            copy_files(directory)
            add_marker(directory)
            (directory / 'site-search.en.json').unlink()
            result = load_both(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('site-search.en.json', result['fallback'])
        self.assertFalse(result['rift_marker'])
        self.assertFalse(result['mentions_marker'])
        self.assertTrue(result['same_cards'])
        self.assertEqual(result['cards'], 1510)


if __name__ == '__main__':
    unittest.main()
