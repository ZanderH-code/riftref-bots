import json
import os
from pathlib import Path
import tempfile
import unittest

import notify_store


TOKEN = 't' * 48
CODE = 'c' * 24


class ConfigTests(unittest.TestCase):
    def make(self, directory, **changes):
        config = {'token': TOKEN, 'openid': '', 'bind_code': CODE,
                  'port': 8765, 'enabled': False, **changes}
        path = Path(directory) / 'notify.env'
        notify_store.write_config(config, path)
        return path

    def test_roundtrip_and_permissions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.make(directory)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            config = notify_store.load_config(path)
            self.assertEqual(config['token'], TOKEN)
            self.assertEqual(config['bind_code'], CODE)
            self.assertFalse(config['enabled'])
            self.assertEqual(config['port'], 8765)

    def test_missing_file_can_be_optional(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'absent.env'
            self.assertIsNone(notify_store.load_config(path, allow_missing=True))
            with self.assertRaises(notify_store.ConfigError):
                notify_store.load_config(path)

    def test_insecure_permissions_symlink_and_unknown_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.make(directory)
            path.chmod(0o644)
            with self.assertRaises(notify_store.ConfigError):
                notify_store.load_config(path)
            path.chmod(0o600)
            path.write_text(path.read_text() + 'RIFTREF_EXTRA=1\n')
            with self.assertRaises(notify_store.ConfigError):
                notify_store.load_config(path)
            path.write_text(f'RIFTREF_NOTIFY_TOKEN={TOKEN}\n')
            link = Path(directory) / 'link.env'
            link.symlink_to(path)
            with self.assertRaises(notify_store.ConfigError):
                notify_store.load_config(link)

    def test_short_token_and_bad_values_rejected(self):
        for token, port, enabled, code in (
                ('short', '8765', '0', CODE),
                (TOKEN, '0', '0', CODE),
                (TOKEN, '8765', 'yes', CODE),
                (TOKEN, '8765', '0', 'short')):
            with tempfile.TemporaryDirectory() as directory:
                with self.subTest(token=token, port=port, enabled=enabled, code=code):
                    with self.assertRaises(notify_store.ConfigError):
                        notify_store.write_config(
                            {'token': token, 'openid': '', 'bind_code': code,
                             'port': port, 'enabled': enabled},
                            Path(directory) / 'notify.env')

    def test_errors_never_echo_secret_values(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'notify.env'
            path.write_text(f'RIFTREF_NOTIFY_TOKEN={TOKEN}\nBAD={TOKEN}\n')
            path.chmod(0o600)
            with self.assertRaises(notify_store.ConfigError) as caught:
                notify_store.load_config(path)
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_bind_consumes_code_and_rejects_symlink_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path = self.make(directory)
            config = notify_store.bind_openid('openid-123', path)
            self.assertEqual(config['openid'], 'openid-123')
            self.assertEqual(config['bind_code'], '')
            self.assertEqual(notify_store.load_config(path)['bind_code'], '')
            link = Path(directory) / 'link.env'
            link.symlink_to(path)
            with self.assertRaises(notify_store.ConfigError):
                notify_store.bind_openid('other', link)


class QueueTests(unittest.TestCase):
    def test_enqueue_peek_ack_and_duplicate(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            first = store.enqueue({'title': 't', 'body': 'b', 'key': 'k'}, now=100)
            second = store.enqueue({'title': 't2', 'body': 'b2', 'key': 'k2'}, now=101)
            self.assertEqual([item['id'] for item in store.peek()],
                             [first['id'], second['id']])
            self.assertEqual(store.count(), 2)
            with self.assertRaises(notify_store.DuplicateNotification):
                store.enqueue({'body': 'b', 'key': 'k'})
            self.assertEqual(store.ack([first['id']]), 1)
            self.assertEqual(store.ack([first['id']]), 0)
            self.assertEqual(store.count(), 1)
            self.assertEqual(store.peek()[0]['id'], second['id'])
            self.assertEqual((Path(directory) / 'notify-queue.jsonl').stat().st_mode & 0o777, 0o600)

    def test_queue_limit_is_one_hundred(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            for index in range(notify_store.MAX_QUEUE):
                store.enqueue({'body': str(index), 'key': str(index)})
            with self.assertRaises(notify_store.QueueFull):
                store.enqueue({'body': 'overflow', 'key': 'overflow'})
            self.assertEqual(store.count(), notify_store.MAX_QUEUE)

    def test_auto_key_and_size_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            item = store.enqueue({'body': 'x' * 5000, 'title': 'y' * 500})
            self.assertLessEqual(len(item['body'].encode()), 1400)
            self.assertLessEqual(len(item['title'].encode()), 120)
            self.assertTrue(item['key'].startswith('auto:'))
            self.assertLessEqual(len(notify_text_message(item)), 1800)

    def test_corrupt_queue_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            store.enqueue({'body': 'good', 'key': 'good'})
            with open(Path(directory) / 'notify-queue.jsonl', 'a') as stream:
                stream.write('{broken\n')
            self.assertEqual(len(store.peek()), 1)


def notify_text_message(item):
    import notify_text
    return notify_text.format_item(item)


class RateTests(unittest.TestCase):
    def test_duplicate_and_minute_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            self.assertEqual(store.allow('one', now=1000), (True, None))
            store.record_sent('one', now=1000)
            self.assertEqual(store.allow('one', now=1001), (False, 'duplicate'))
            self.assertEqual(store.allow('one', now=1000 + notify_store.DEDUPE_SECONDS + 1),
                             (True, None))
            for index in range(20):
                store.record_sent(f'k{index}', now=2000)
            self.assertEqual(store.allow('another', now=2001), (False, 'rate_minute'))
            self.assertEqual(store.allow('another', now=2061), (True, None))

    def test_daily_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            state = {'sent': {}, 'minute': [],
                     'day': {'date': '1970-01-01', 'count': 1000}}
            store._write_json(store.sent_path, state)
            self.assertEqual(store.allow('x', now=0), (False, 'rate_day'))
            self.assertEqual(store.allow('x', now=86400), (True, None))

    def test_watch_state_is_atomic_and_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            store = notify_store.NotifyStore(directory)
            store.save_watch({'revision': 'r1'})
            self.assertEqual(store.load_watch(), {'revision': 'r1'})
            self.assertEqual(store.watch_path.stat().st_mode & 0o777, 0o600)


if __name__ == '__main__':
    unittest.main()
