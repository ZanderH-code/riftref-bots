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
    def test_builtin_copy_external_data_matches_builtin(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / 'versions' / 'copy'
            copy_files(directory)
            self.assertEqual(fingerprint(directory), fingerprint())


if __name__ == '__main__':
    unittest.main()
