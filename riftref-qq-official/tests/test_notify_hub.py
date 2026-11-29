import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

import notify_hub
import notify_sender
import notify_store

ROOT = Path(__file__).resolve().parents[1]
TOKEN = 'h' * 48
OPENID = 'bound-openid'


class FakeSender:
    def __init__(self):
        self.calls = []
        self.attempts = 0
        self.error = None

    async def send_proactive(self, openid, text):
        self.attempts += 1
        if self.error:
            raise self.error
        self.calls.append((openid, text))
        return {'status': 200}


class FakeWatcher:
    def __init__(self, item=None):
        self.item = item
        self.polls = 0

    def poll(self):
        self.polls += 1
        item, self.item = self.item, None
        return item


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.config_path = base / 'notify.env'
        self.state_path = base / 'state'
        self.now = 1000.0
        self.sender = FakeSender()
        self.store = notify_store.NotifyStore(self.state_path)
        notify_store.write_config({
            'token': TOKEN, 'openid': OPENID, 'bind_code': '',
            'port': 8765, 'enabled': True}, self.config_path)

    def tearDown(self):
        self.temporary.cleanup()

    def service(self, **kwargs):
        return notify_hub.NotifyService(
            self.config_path, store=self.store,
            watcher=kwargs.pop('watcher', FakeWatcher()), sender=self.sender,
            clock=lambda: self.now, **kwargs)

    async def test_submit_sends_once_and_dedupes(self):
        service = self.service()
        status, body = await service.submit({'title': '更新', 'body': '新资料', 'key': 'k1'})
        self.assertEqual((status, body['status']), (202, 'sent'))
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.sender.calls[0][0], OPENID)
        self.assertIn('新资料', self.sender.calls[0][1])
        self.assertEqual(self.store.count(), 0)
        status, body = await service.submit({'body': '新资料', 'key': 'k1'})
        self.assertEqual(status, 409)
        self.assertEqual(len(self.sender.calls), 1)
        await service.close()

    async def test_disabled_unbound_and_invalid(self):
        service = self.service()
        notify_store.write_config({'token': TOKEN, 'openid': '', 'bind_code': '',
                                   'port': 8765, 'enabled': False}, self.config_path)
        self.assertEqual((await service.submit({'body': 'x'}))[0], 503)
        notify_store.write_config({'token': TOKEN, 'openid': '', 'bind_code': '',
                                   'port': 8765, 'enabled': True}, self.config_path)
        self.assertEqual((await service.submit({'body': 'x'}))[0], 503)
        notify_store.write_config({'token': TOKEN, 'openid': OPENID, 'bind_code': '',
                                   'port': 8765, 'enabled': True}, self.config_path)
        self.assertEqual((await service.submit({'body': ''}))[0], 400)
        self.assertEqual((await service.submit({'body': 'x', 'url': 'http://bad'}))[0], 400)
        await service.close()

    async def test_local_rate_queues_then_drain_sends(self):
        for index in range(notify_store.RATE_PER_MINUTE):
            self.store.record_sent(f'old-{index}', now=self.now)
        service = self.service()
        status, body = await service.submit({'body': 'queued', 'key': 'rate-key'})
        self.assertEqual(status, 429)
        self.assertEqual(body['status'], 'queued')
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.sender.calls, [])
        self.now += 61
        self.assertEqual(await service.process_queue(5), 1)
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.store.count(), 0)
        await service.close()

    async def test_queue_rate_failure_backs_off_fifteen_minutes(self):
        self.store.enqueue({'body': 'queued', 'key': 'retry-key'})
        service = self.service()
        self.sender.error = notify_sender.NotifySendError('rate_recipient')
        self.assertEqual(await service.process_queue(1), 0)
        self.assertEqual(self.sender.attempts, 1)
        self.now += 14 * 60
        self.assertEqual(await service.process_queue(1), 0)
        self.assertEqual(self.sender.attempts, 1)
        self.now += 2 * 60
        self.sender.error = None
        self.assertEqual(await service.process_queue(1), 1)
        self.assertEqual(self.sender.attempts, 2)
        self.assertEqual(self.store.count(), 0)
        await service.close()

    async def test_queue_user_closed_backs_off_fifteen_minutes(self):
        self.store.enqueue({'body': 'queued', 'key': 'closed-key'})
        service = self.service()
        self.sender.error = notify_sender.NotifySendError('user_closed')
        self.assertEqual(await service.process_queue(1), 0)
        self.assertEqual(self.sender.attempts, 1)
        self.now += 14 * 60
        self.assertEqual(await service.process_queue(1), 0)
        self.assertEqual(self.sender.attempts, 1)
        self.now += 2 * 60
        self.sender.error = None
        self.assertEqual(await service.process_queue(1), 1)
        self.assertEqual(self.sender.attempts, 2)
        await service.close()

    async def test_success_does_not_block_next_queue_item(self):
        self.store.enqueue({'body': 'one', 'key': 'one'})
        self.store.enqueue({'body': 'two', 'key': 'two'})
        service = self.service()
        self.assertEqual(await service.process_queue(5), 2)
        self.assertEqual(self.sender.attempts, 2)
        self.assertEqual(len(self.sender.calls), 2)
        self.assertEqual(self.store.count(), 0)
        await service.close()

    async def test_http_submit_still_queues_during_backoff(self):
        self.store.enqueue({'body': 'first', 'key': 'first'})
        service = self.service()
        self.sender.error = notify_sender.NotifySendError('rate_recipient')
        self.assertEqual(await service.process_queue(1), 0)
        self.now += 60
        status, body = await service.submit({'body': 'during-backoff', 'key': 'second'})
        self.assertEqual(status, 429)
        self.assertEqual(body['status'], 'queued')
        self.assertEqual(self.sender.attempts, 2)
        self.assertEqual(self.store.count(), 2)
        self.assertEqual(await service.process_queue(1), 0)
        self.assertEqual(self.sender.attempts, 2)
        await service.close()

    async def test_platform_errors_keep_item_queued(self):
        service = self.service()
        for reason, expected in (('rate_recipient', 429), ('user_closed', 202),
                                 ('transient', 202), ('auth', 503)):
            with self.subTest(reason=reason):
                self.sender.error = notify_sender.NotifySendError(reason)
                status, body = await service.submit(
                    {'body': reason, 'key': 'error-' + reason})
                self.assertEqual(status, expected)
                self.assertEqual(body['status'], 'queued')
        self.sender.error = None
        self.assertGreaterEqual(self.store.count(), 4)
        await service.close()

    async def test_platform_duplicate_is_acknowledged_without_second_send(self):
        service = self.service()
        self.sender.error = notify_sender.NotifySendError('duplicate')
        status, body = await service.submit({'body': 'dup', 'key': 'dup-key'})
        self.assertEqual((status, body), (409, {'error': 'duplicate'}))
        self.assertEqual(self.store.count(), 0)
        self.sender.error = None
        status, _ = await service.submit({'body': 'dup', 'key': 'dup-key'})
        self.assertEqual(status, 409)
        self.assertEqual(self.sender.calls, [])
        await service.close()

    async def test_watcher_and_health_do_not_expose_identity(self):
        item = {'title': 'RiftRef 网站资料已更新', 'body': 'r2', 'url': '',
                'key': 'site:r2'}
        watcher = FakeWatcher(item)
        service = self.service(watcher=watcher)
        status, body = await service.poll_once()
        self.assertEqual((status, body['status']), (202, 'sent'))
        self.assertEqual(watcher.polls, 1)
        health = service.health()
        self.assertTrue(health['ok'])
        self.assertTrue(health['enabled'])
        self.assertTrue(health['bound'])
        serialized = json.dumps(health, ensure_ascii=False)
        self.assertNotIn(OPENID, serialized)
        self.assertNotIn(TOKEN, serialized)
        await service.close()

    async def test_unbound_watcher_update_waits_in_queue(self):
        notify_store.write_config({'token': TOKEN, 'openid': '', 'bind_code': '',
                                   'port': 8765, 'enabled': True}, self.config_path)
        item = {'title': 'RiftRef 网站资料已更新', 'body': 'r2', 'url': '',
                'key': 'site:r2'}
        watcher = FakeWatcher(item)
        service = self.service(watcher=watcher)
        status, body = await service.poll_once()
        self.assertEqual(status, 202)
        self.assertEqual(body['reason'], 'unbound')
        self.assertEqual(self.store.count(), 1)
        self.assertEqual(self.sender.calls, [])
        await service.close()


class HubProcessTests(unittest.TestCase):
    def test_start_health_notify_and_sigterm(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            config_path = base / 'notify.env'
            notify_store.write_config({'token': TOKEN, 'openid': '', 'bind_code': '',
                                       'port': 1, 'enabled': False}, config_path)
            probe = socket.socket()
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
            probe.close()
            config = notify_store.load_config(config_path)
            config['port'] = port
            notify_store.write_config(config, config_path)
            env = os.environ.copy()
            env.update({
                'PYTHONDONTWRITEBYTECODE': '1',
                'RIFTREF_NOTIFY_CONFIG': str(config_path),
                'RIFTREF_NOTIFY_STATE_DIR': str(base / 'state'),
                'RIFTREF_DATA_ROOT': str(base / 'data'),
                'RIFTREF_CREDENTIALS_FILE': str(base / 'absent-credentials.env'),
            })
            process = subprocess.Popen(
                [sys.executable, str(ROOT / 'notify_hub.py')], cwd=ROOT, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                health = None
                for _ in range(100):
                    try:
                        with urllib.request.urlopen(
                                f'http://127.0.0.1:{port}/healthz', timeout=0.5) as response:
                            health = json.loads(response.read())
                        break
                    except (urllib.error.URLError, ConnectionError, TimeoutError):
                        time.sleep(0.1)
                self.assertIsNotNone(health, process.stderr.read() if process.poll() is not None else '')
                self.assertTrue(health['ok'])
                self.assertFalse(health['enabled'])
                self.assertNotIn(TOKEN, json.dumps(health))
                request = urllib.request.Request(
                    f'http://127.0.0.1:{port}/notify',
                    data=json.dumps({'body': 'hello'}).encode(),
                    headers={'Authorization': 'Bearer ' + TOKEN,
                             'Content-Type': 'application/json'}, method='POST')
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=5)
                self.assertEqual(caught.exception.code, 503)
                caught.exception.close()
                bad = urllib.request.Request(
                    f'http://127.0.0.1:{port}/notify', data=b'{}',
                    headers={'Authorization': 'Bearer wrong'}, method='POST')
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(bad, timeout=5)
                self.assertEqual(caught.exception.code, 401)
                caught.exception.close()
                process.send_signal(signal.SIGTERM)
                process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


if __name__ == '__main__':
    unittest.main()
