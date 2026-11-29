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
MARKER = 'TEST-0001/测试标记卡'
FILES = tuple(datafiles.FILES.values())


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


def load_in_subprocess(data_dir=None, root=None):
    env = os.environ.copy()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.pop('RIFTREF_DATA_DIR', None)
    if data_dir is not None:
        env['RIFTREF_DATA_DIR'] = str(data_dir)
    args = ''
    if root is not None:
        args = f', root={str(root)!r}'
    code = (
        "import json,datafiles\n"
        f"d=datafiles.load_dataset({args.lstrip(', ')})\n"
        "print(json.dumps({'kind':d['source']['kind'],"
        "'revision':d['source']['revision'],"
        "'fallback':d['source']['fallback_reason'],"
        "'path':d['source']['path'],"
        f"'marker':any(c.get('id')=={MARKER!r} for c in d['cards_zh']['cards']),"
        "'cards':len(d['cards_zh']['cards'])},ensure_ascii=False))\n"
    )
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


class DatafilesTests(unittest.TestCase):
    def test_unset_uses_builtin(self):
        result = load_in_subprocess()
        self.assertEqual(result['kind'], 'builtin')
        self.assertEqual(result['revision'], 'data')
        self.assertIsNone(result['fallback'])
        self.assertEqual(result['cards'], 1510)

    def test_valid_external_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'r1'
            copy_files(directory)
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'external')
        self.assertEqual(result['revision'], 'r1')
        self.assertIsNone(result['fallback'])
        self.assertEqual(Path(result['path']).name, 'r1')
        self.assertEqual(result['cards'], 1510)

    def test_symlink_revision_changes_only_after_restart(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            for name in ('r1', 'r2'):
                copy_files(base / 'versions' / name)
            add_marker(base / 'versions' / 'r2')
            current = base / 'current'
            current.symlink_to(base / 'versions' / 'r1', target_is_directory=True)
            first = load_in_subprocess(current)
            current.unlink()
            current.symlink_to(base / 'versions' / 'r2', target_is_directory=True)
            second = load_in_subprocess(current)
        self.assertEqual(first['revision'], 'r1')
        self.assertFalse(first['marker'])
        self.assertEqual(second['revision'], 'r2')
        self.assertTrue(second['marker'])

    def test_missing_directory_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = load_in_subprocess(Path(temporary) / 'absent')
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('外部目录不可用', result['fallback'])

    def test_missing_file_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'r1'
            copy_files(directory)
            (directory / 'site-search.en.json').unlink()
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('site-search.en.json', result['fallback'])
        self.assertIn('文件不存在', result['fallback'])

    def test_truncated_json_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'r1'
            copy_files(directory)
            (directory / 'cards-catalog.json').write_text('{"cards": [', encoding='utf-8')
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('cards-catalog.json', result['fallback'])
        self.assertIn('JSON', result['fallback'])

    def test_missing_fields_fall_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'r1'
            copy_files(directory)
            (directory / 'site-search.en.json').write_text(
                json.dumps({'items': [{'kind': 'Rule'}]}), encoding='utf-8')
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('site-search.en.json', result['fallback'])
        self.assertIn('href 不是非空字符串', result['fallback'])

    def test_count_below_half_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'r1'
            copy_files(directory)
            path = directory / 'cards-catalog.zh-CN.json'
            payload = json.loads(path.read_text(encoding='utf-8'))
            payload['cards'] = payload['cards'][:100]
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('cards-catalog.zh-CN.json', result['fallback'])
        self.assertIn('50%', result['fallback'])

    def test_empty_file_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'r1'
            copy_files(directory)
            (directory / 'rule-editions.json').write_text('', encoding='utf-8')
            result = load_in_subprocess(directory)
        self.assertEqual(result['kind'], 'builtin')
        self.assertIn('rule-editions.json', result['fallback'])

    def test_validate_accepts_filename_keyed_group(self):
        parsed = {name: json.loads((ROOT / 'data' / name).read_text(encoding='utf-8'))
                  for name in FILES}
        self.assertEqual(datafiles.validate_dataset(parsed), [])

    def test_broken_builtin_raises(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(RuntimeError):
                datafiles.load_dataset(root=temporary)

    def test_fallback_logs_one_warning_without_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / 'data').symlink_to(ROOT / 'data', target_is_directory=True)
            with mock.patch.dict(os.environ,
                                 {'RIFTREF_DATA_DIR': str(root / 'absent')}):
                with self.assertLogs('riftref', level='WARNING') as captured:
                    result = datafiles.load_dataset(root=root)
        self.assertEqual(result['source']['kind'], 'builtin')
        self.assertEqual(len(captured.records), 1)
        message = captured.records[0].getMessage()
        self.assertIn('builtin', message)
        self.assertIn('外部目录不可用', message)


if __name__ == '__main__':
    unittest.main()
