import json
from pathlib import Path
import tempfile
import unittest

import notify_store
import watch_site_updates


class WatchTests(unittest.TestCase):
    def make_root(self, directory):
        root = Path(directory) / 'data'
        for revision in ('r1', 'r2'):
            version = root / 'versions' / revision
            version.mkdir(parents=True)
            (version / 'manifest.json').write_text(json.dumps({
                'revision': revision,
                'referenceVersion': 'ref-' + revision,
                'assetVersion': 'asset-' + revision,
            }))
        (root / 'current').symlink_to(root / 'versions' / 'r1', target_is_directory=True)
        (root / 'state.json').write_text(json.dumps({
            'current': 'r1', 'previous': None, 'state': 'switched'}))
        return root

    def switch(self, root, revision):
        current = root / 'current'
        current.unlink()
        current.symlink_to(root / 'versions' / revision, target_is_directory=True)
        (root / 'state.json').write_text(json.dumps({
            'current': revision, 'previous': 'r1', 'state': 'switched'}))

    def test_baseline_change_and_quiet_same_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_root(directory)
            store = notify_store.NotifyStore(Path(directory) / 'state')
            watcher = watch_site_updates.SiteWatcher(store, root, clock=lambda: 1000)
            self.assertIsNone(watcher.poll())
            first = store.load_watch()
            self.assertEqual(first['revision'], 'r1')
            self.assertEqual(first['baseline_at'], '1970-01-01T00:16:40+00:00')
            self.assertIsNone(watcher.poll())
            self.assertNotIn('last_notified_at', store.load_watch())

            self.switch(root, 'r2')
            watcher.clock = lambda: 1060
            item = watcher.poll()
            self.assertIsNotNone(item)
            self.assertEqual(item['key'], 'site:r2')
            self.assertIn('RiftRef 网站资料已更新', item['title'])
            self.assertIn('r2', item['body'])
            self.assertIn('r1', item['body'])
            self.assertIn('ref-r2', item['body'])
            self.assertIn('asset-r2', item['body'])
            self.assertLessEqual(len(item['body'].encode()), 1400)
            saved = store.load_watch()
            self.assertEqual(saved['revision'], 'r2')
            self.assertEqual(saved['last_notified_at'], '1970-01-01T00:17:40+00:00')
            self.assertFalse(saved['rollback'])
            self.assertIsNone(watcher.poll())

    def test_returning_to_seen_revision_uses_rollback_wording(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_root(directory)
            store = notify_store.NotifyStore(Path(directory) / 'state')
            watcher = watch_site_updates.SiteWatcher(store, root, clock=lambda: 1000)
            watcher.poll()
            self.switch(root, 'r2')
            self.assertIsNotNone(watcher.poll())
            self.switch(root, 'r1')
            item = watcher.poll()
            self.assertTrue(store.load_watch()['rollback'])
            self.assertIn('回退', item['title'])
            self.assertIn('r1', item['body'])
            self.assertEqual(item['key'], 'site:r1')

    def test_corrupt_state_is_reported_and_recovers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_root(directory)
            store = notify_store.NotifyStore(Path(directory) / 'state')
            watcher = watch_site_updates.SiteWatcher(store, root, clock=lambda: 1000)
            watcher.poll()
            (root / 'state.json').write_text('{broken')
            with self.assertLogs('riftref', level='WARNING') as logs:
                self.assertIsNone(watcher.poll())
            self.assertEqual(store.load_watch()['last_error'], 'JSONDecodeError')
            self.assertIn('JSONDecodeError', logs.output[0])
            self.assertIsNone(watcher.poll())  # no repeated warning
            (root / 'state.json').write_text(json.dumps({'current': 'r1'}))
            self.assertIsNone(watcher.poll())
            self.assertIsNone(store.load_watch()['last_error'])

    def test_missing_current_and_manifest_are_safe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'data'
            root.mkdir()
            (root / 'state.json').write_text('{}')
            store = notify_store.NotifyStore(Path(directory) / 'state')
            watcher = watch_site_updates.SiteWatcher(store, root)
            self.assertIsNone(watcher.poll())
            self.assertIn('last_error', store.load_watch())
            self.assertEqual(watch_site_updates.POLL_SECONDS, 60)

    def test_current_outside_root_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.make_root(directory)
            outside = Path(directory) / 'outside'
            outside.mkdir()
            (outside / 'manifest.json').write_text('{"revision":"evil"}')
            (root / 'current').unlink()
            (root / 'current').symlink_to(outside, target_is_directory=True)
            store = notify_store.NotifyStore(Path(directory) / 'state')
            watcher = watch_site_updates.SiteWatcher(store, root)
            self.assertIsNone(watcher.poll())
            self.assertEqual(store.load_watch()['last_error'], 'ValueError')


if __name__ == '__main__':
    unittest.main()
