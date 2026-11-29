import hashlib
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

# Fingerprint of riftsearch.load_data() at e9b52e9 (the live commit).
BASELINE = {
    'count_items': 5681,
    'count_cards': 1510,
    'count_en_cards': 1408,
    'count_index': 12917,
    'count_core': 2495,
    'count_tournament': 975,
    'count_errata': 92,
    'count_editions': 2,
    'sha_items': '21f23db621eae1f6b0f13ada73b946bd7b889c205f07aa6309f7bb4e0f84aaa0',
    'sha_cards': '8b2ae292fa11540c8fb7224c94c396ffdfe99b17d2cc7ae873fc251e1d81d5c9',
    'sha_en_cards': 'a9e3f470daae6c33d5fcb184b4d9dc1e1ac50b053c412724c0b7e28c71f03b53',
    'sha_index': 'a86f482ff0d2db5c9d015ec4bc5b5aab2d6cd52a2a57ee5e257089c9af3b95ca',
    'sha_editions': '0f3539487efc7a590d122a093d8e7de552469638dc18a5bbd496814f9dc9f08e',
}


def copy_files(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        shutil.copyfile(ROOT / 'data' / name, destination / name)


def fingerprint(data_dir=None):
    env = os.environ.copy()
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    env.pop('RIFTREF_DATA_DIR', None)
    if data_dir is not None:
        env['RIFTREF_DATA_DIR'] = str(data_dir)
    code = (
        "import hashlib,json,riftsearch\n"
        "D=riftsearch.DATA\n"
        "h=lambda v:hashlib.sha256(json.dumps(v,ensure_ascii=False,"
        "sort_keys=True,separators=(',',':')).encode()).hexdigest()\n"
        "fp={}\n"
        "for k in ('items','cards','en_cards','index','core','tournament','errata','editions'):\n"
        "    fp['count_'+k]=len(D[k])\n"
        "for k in ('items','cards','en_cards','index','editions'):\n"
        "    fp['sha_'+k]=h(D[k])\n"
        "print(json.dumps(fp,ensure_ascii=False,sort_keys=True))\n"
    )
    result = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout.strip().splitlines()[-1])


class DataEquivalenceTests(unittest.TestCase):
    def test_builtin_data_matches_live_commit(self):
        self.assertEqual(fingerprint(), BASELINE)

    def test_builtin_copy_external_data_matches_builtin(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'copy'
            copy_files(directory)
            self.assertEqual(fingerprint(directory), BASELINE)


if __name__ == '__main__':
    unittest.main()
