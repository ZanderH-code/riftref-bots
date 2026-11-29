import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import datafiles

ROOT = Path(__file__).resolve().parents[1]
FILES = ('cards-catalog.json', 'cards-catalog.zh-CN.json', 'site-search.en.json',
         'site-search.zh-CN.json', 'rule-editions.json')
MARKER = 'TEST-0001/测试标记卡'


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


class BuildFallbackTests(unittest.TestCase):
    def make_root(self, temporary):
        root = Path(temporary) / 'root'
        root.mkdir()
        (root / 'data').symlink_to(ROOT / 'data', target_is_directory=True)
        external = Path(temporary) / 'external'
        copy_files(external)
        return root, external

    def test_search_build_exception_falls_back_to_builtin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, external = self.make_root(temporary)
            with mock.patch.dict(os.environ, {'RIFTREF_DATA_DIR': str(external)}):
                with mock.patch('dataset_build.build_search_data',
                                side_effect=TypeError('boom')):
                    result = datafiles.load_dataset(root=root)
            datafiles._CACHE.pop(str(root.resolve()), None)
        self.assertEqual(result['source']['kind'], 'builtin')
        self.assertIn('构建失败', result['source']['fallback_reason'])
        self.assertIn('TypeError', result['source']['fallback_reason'])

    def test_card_index_build_exception_falls_back_to_builtin(self):
        with tempfile.TemporaryDirectory() as temporary:
            root, external = self.make_root(temporary)
            with mock.patch.dict(os.environ, {'RIFTREF_DATA_DIR': str(external)}):
                with mock.patch('dataset_build.build_card_indexes',
                                side_effect=TypeError('boom')):
                    result = datafiles.load_dataset(root=root)
            datafiles._CACHE.pop(str(root.resolve()), None)
        self.assertEqual(result['source']['kind'], 'builtin')
        self.assertIn('构建失败', result['source']['fallback_reason'])
        self.assertIn('TypeError', result['source']['fallback_reason'])

    def test_both_modules_share_builtin_after_search_build_failure(self):
        self.assert_modules_agree('search')

    def test_both_modules_share_builtin_after_card_build_failure(self):
        self.assert_modules_agree('cards')

    def assert_modules_agree(self, stage):
        with tempfile.TemporaryDirectory() as temporary:
            external = Path(temporary) / 'external'
            copy_files(external)
            add_marker(external)
            env = os.environ.copy()
            env['PYTHONDONTWRITEBYTECODE'] = '1'
            env['RIFTREF_DATA_DIR'] = str(external)
            if stage == 'search':
                patch = ("real=dataset_build.build_search_data\n"
                         "def boom(ds):\n"
                         f"    if any(c.get('id')=={MARKER!r} for c in ds['cards_zh']['cards']):\n"
                         "        raise TypeError('boom')\n"
                         "    return real(ds)\n"
                         "dataset_build.build_search_data=boom\n")
            else:
                patch = ("real=dataset_build.build_card_indexes\n"
                         "def boom(ds, glossary):\n"
                         f"    if any(c.get('id')=={MARKER!r} for c in ds['cards_zh']['cards']):\n"
                         "        raise TypeError('boom')\n"
                         "    return real(ds, glossary)\n"
                         "dataset_build.build_card_indexes=boom\n")
            code = (
                "import json,dataset_build\n"
                + patch +
                "import riftsearch,card_mentions\n"
                "print(json.dumps({"
                "'rift':riftsearch.DATA_SOURCE,'cards':card_mentions.DATA_SOURCE,"
                f"'marker':any(c.get('id')=={MARKER!r} for c in riftsearch.DATA['cards'])"
                "},ensure_ascii=False))\n"
            )
            result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                                    capture_output=True, text=True, timeout=180)
            if result.returncode != 0:
                raise AssertionError(result.stderr)
            payload = json.loads(result.stdout.strip().splitlines()[-1])
        self.assertEqual(payload['rift']['kind'], 'builtin')
        self.assertEqual(payload['cards']['kind'], 'builtin')
        self.assertEqual(payload['rift'], payload['cards'])
        self.assertIn('构建失败', payload['rift']['fallback_reason'])
        self.assertFalse(payload['marker'])


if __name__ == '__main__':
    unittest.main()
