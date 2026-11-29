import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ('cards-catalog.json', 'cards-catalog.zh-CN.json', 'site-search.en.json',
         'site-search.zh-CN.json', 'rule-editions.json')


def copy_files(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copyfile(ROOT / 'data' / name, destination / name)


def health(data_dir=None):
    env = os.environ.copy()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.pop('RIFTREF_DATA_DIR', None)
    if data_dir is not None:
        env['RIFTREF_DATA_DIR'] = str(data_dir)
    result = subprocess.run([sys.executable, 'qqbot.py', '--health'], cwd=ROOT,
                            env=env, capture_output=True, text=True, timeout=120)
    return result.returncode, json.loads(result.stdout.strip().splitlines()[-1])


class DataSourceHealthTests(unittest.TestCase):
    def test_builtin_health_fields(self):
        code, payload = health()
        self.assertEqual(code, 0)
        self.assertTrue(payload['healthy'])
        self.assertEqual(payload['data_source'], 'builtin')
        self.assertEqual(payload['data_revision'], 'data')

    def test_external_health_fields(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'r1'
            copy_files(directory)
            code, payload = health(directory)
        self.assertEqual(code, 0)
        self.assertTrue(payload['healthy'])
        self.assertEqual(payload['data_source'], 'external')
        self.assertEqual(payload['data_revision'], 'r1')

    def test_broken_external_health_reports_builtin(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'r1'
            copy_files(directory)
            (directory / 'rule-editions.json').unlink()
            code, payload = health(directory)
        self.assertEqual(code, 0)
        self.assertEqual(payload['data_source'], 'builtin')
        self.assertEqual(payload['data_revision'], 'data')

    def test_startup_log_line(self):
        import qqbot
        self.assertEqual(qqbot.data_source_log_line(
            {'kind': 'builtin', 'revision': 'data'}), '资料来源: builtin')
        self.assertEqual(qqbot.data_source_log_line(
            {'kind': 'external', 'revision': 'r7'}),
            '资料来源: external revision=r7')


if __name__ == '__main__':
    unittest.main()
