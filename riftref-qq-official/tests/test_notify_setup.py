import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import notify_store

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / 'scripts' / 'notify_setup.py'


class SetupScriptTests(unittest.TestCase):
    def run_script(self, directory, *args):
        env = os.environ.copy()
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['RIFTREF_NOTIFY_CONFIG'] = str(Path(directory) / 'notify.env')
        return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=ROOT,
                              env=env, capture_output=True, text=True, timeout=30)

    def test_init_status_force_and_secret_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'notify.env'
            created = self.run_script(directory, 'init')
            self.assertEqual(created.returncode, 0, created.stderr)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            first = notify_store.load_config(path)
            self.assertGreaterEqual(len(first['token']), 32)
            self.assertGreaterEqual(len(first['bind_code']), 20)
            self.assertFalse(first['enabled'])
            combined = created.stdout + created.stderr
            for secret in (first['token'], first['bind_code']):
                self.assertNotIn(secret, combined)
            self.assertIn(str(path), created.stdout)

            status = self.run_script(directory, 'status')
            self.assertEqual(status.returncode, 0, status.stderr)
            payload = json.loads(status.stdout)
            self.assertTrue(payload['valid'])
            self.assertTrue(payload['token_configured'])
            self.assertTrue(payload['bind_code_configured'])
            self.assertFalse(payload['openid_configured'])
            for secret in (first['token'], first['bind_code']):
                self.assertNotIn(secret, status.stdout)

            duplicate = self.run_script(directory, 'init')
            self.assertNotEqual(duplicate.returncode, 0)
            self.assertEqual(notify_store.load_config(path)['token'], first['token'])

            forced = self.run_script(directory, 'init', '--force', '--enable', '--port', '9876')
            self.assertEqual(forced.returncode, 0, forced.stderr)
            second = notify_store.load_config(path)
            self.assertNotEqual(second['token'], first['token'])
            self.assertNotEqual(second['bind_code'], first['bind_code'])
            self.assertTrue(second['enabled'])
            self.assertEqual(second['port'], 9876)

    def test_reset_bind_clears_openid_and_keeps_token(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.run_script(directory, 'init').returncode, 0)
            path = Path(directory) / 'notify.env'
            before = notify_store.load_config(path)
            notify_store.bind_openid('mock-openid', path)
            reset = self.run_script(directory, 'reset-bind')
            self.assertEqual(reset.returncode, 0, reset.stderr)
            after = notify_store.load_config(path)
            self.assertEqual(after['token'], before['token'])
            self.assertEqual(after['openid'], '')
            self.assertNotEqual(after['bind_code'], before['bind_code'])
            self.assertNotIn(after['bind_code'], reset.stdout + reset.stderr)

    def test_status_reports_insecure_file_without_echoing_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'notify.env'
            path.write_text('RIFTREF_NOTIFY_TOKEN=' + 's' * 40 + '\n')
            path.chmod(0o644)
            status = self.run_script(directory, 'status')
            self.assertEqual(status.returncode, 1)
            payload = json.loads(status.stdout)
            self.assertTrue(payload['exists'])
            self.assertFalse(payload['valid'])
            self.assertNotIn('s' * 40, status.stdout)


if __name__ == '__main__':
    unittest.main()
