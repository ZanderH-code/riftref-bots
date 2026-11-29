#!/usr/bin/env python3
"""Run the loopback notification API, site watcher and QQ delivery queue."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import sys
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout, web

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import notify_http
import notify_sender
import notify_store
import notify_text
import watch_site_updates

LOG = logging.getLogger('riftref')
QUEUE_BACKOFF_SECONDS = 15 * 60


class NotifyService:
    """Serialized submit/delivery backend shared by HTTP and the watcher."""

    def __init__(self, config_path=None, *, store=None, watcher=None,
                 sender=None, appid='', secret='', clock=None):
        self.config_path = notify_store.config_path(config_path)
        self.store = store or notify_store.NotifyStore()
        self.watcher = watcher or watch_site_updates.SiteWatcher(self.store)
        self.sender = sender
        self.appid = appid
        self.secret = secret
        self.clock = clock
        self.lock = asyncio.Lock()
        self.session = None
        self.queue_backoff_until = 0.0

    def _defer_queue(self):
        self.queue_backoff_until = max(
            self.queue_backoff_until, self.now() + QUEUE_BACKOFF_SECONDS)

    def now(self):
        return float(self.clock() if self.clock is not None
                     else datetime.now(timezone.utc).timestamp())

    def config(self):
        try:
            return notify_store.load_config(self.config_path)
        except Exception:
            return None

    async def close(self):
        if self.session is not None:
            await self.session.close()
            self.session = None

    async def _get_sender(self):
        if self.sender is not None:
            return self.sender
        if not self.appid or not self.secret:
            raise notify_sender.NotifySendError('auth')
        if self.session is None:
            self.session = ClientSession(timeout=ClientTimeout(total=30))
        self.sender = notify_sender.ProactiveSender(
            self.session, self.appid, self.secret)
        return self.sender

    async def _send_and_ack(self, item, config):
        """Attempt one queued item; return (status, body, sent)."""
        openid = config.get('openid') if config else None
        if not openid:
            return 503, {'error': 'unbound'}, False
        try:
            sender = await self._get_sender()
        except Exception:
            self._defer_queue()
            return 503, {'status': 'queued', 'reason': 'unavailable'}, False
        try:
            await sender.send_proactive(openid, notify_text.format_item(item))
        except notify_sender.NotifySendError as error:
            if error.reason == 'duplicate':
                self._record_and_ack(item)
                return 409, {'error': 'duplicate'}, False
            self._defer_queue()
            if error.reason in ('rate_recipient', 'rate_global'):
                return 429, {'status': 'queued', 'reason': error.reason,
                             'queue': self.store.count()}, False
            if error.reason == 'auth':
                return 503, {'status': 'queued', 'reason': 'auth'}, False
            return 202, {'status': 'queued', 'reason': error.reason,
                         'queue': self.store.count()}, False
        except Exception:
            self._defer_queue()
            return 202, {'status': 'queued', 'reason': 'transient',
                         'queue': self.store.count()}, False
        self._record_and_ack(item)
        return 202, {'status': 'sent', 'id': item['id']}, True

    def _record_and_ack(self, item):
        try:
            self.store.record_sent(item['key'], now=self.now())
        except Exception as error:
            LOG.warning('通知去重状态写入失败 (%s)', type(error).__name__)
        try:
            self.store.ack([item['id']])
        except Exception as error:
            LOG.warning('通知队列确认写入失败 (%s)', type(error).__name__)

    async def _submit_locked(self, payload):
        config = self.config()
        if not config:
            return 503, {'error': 'not_configured'}
        if not config['enabled']:
            return 503, {'error': 'disabled'}
        if not config.get('openid'):
            return 503, {'error': 'unbound'}
        try:
            item = notify_text.normalize_item(payload)
        except notify_text.InvalidNotification:
            return 400, {'error': 'invalid_notification'}
        allowed, reason = self.store.allow(item['key'], now=self.now())
        if reason == 'duplicate':
            return 409, {'error': 'duplicate'}
        try:
            stored = self.store.enqueue(item, now=self.now())
        except notify_store.DuplicateNotification:
            return 409, {'error': 'duplicate'}
        except notify_store.QueueFull:
            return 503, {'error': 'queue_full'}
        except Exception:
            return 503, {'error': 'unavailable'}
        if not allowed:
            return 429, {'status': 'queued', 'reason': reason,
                         'queue': self.store.count()}
        status, body, sent = await self._send_and_ack(stored, config)
        if not sent and status == 202:
            body = {**body, 'id': stored['id']}
        return status, body

    async def submit(self, payload):
        async with self.lock:
            return await self._submit_locked(payload)

    async def process_queue(self, limit=1):
        async with self.lock:
            if self.now() < self.queue_backoff_until:
                return 0
            config = self.config()
            if not config or not config['enabled'] or not config.get('openid'):
                return 0
            sent = 0
            for item in self.store.peek(limit):
                allowed, reason = self.store.allow(item['key'], now=self.now())
                if reason == 'duplicate':
                    self.store.ack([item['id']])
                    continue
                if not allowed:
                    break
                _, _, delivered = await self._send_and_ack(item, config)
                if not delivered:
                    break
                sent += 1
            return sent

    async def poll_once(self):
        config = self.config()
        if not config or not config['enabled']:
            return None
        item = self.watcher.poll()
        if item is None:
            return None
        if not config.get('openid'):
            # Keep an automatic revision change until binding.  The API still
            # rejects explicit submissions without a recipient, but a queued
            # website update can be delivered passively after /通知绑定.
            async with self.lock:
                try:
                    stored = self.store.enqueue(item, now=self.now())
                except notify_store.DuplicateNotification:
                    return 409, {'error': 'duplicate'}
                except notify_store.QueueFull:
                    return 503, {'error': 'queue_full'}
                return 202, {'status': 'queued', 'reason': 'unbound',
                             'id': stored['id'], 'queue': self.store.count()}
        return await self.submit(item)

    def health(self):
        config = self.config()
        try:
            queue = self.store.count()
        except Exception:
            queue = None
        try:
            rate = self.store.rate_snapshot(now=self.now())
        except Exception:
            rate = None
        try:
            watch = self.store.load_watch()
        except Exception:
            watch = {}
        return {
            'ok': config is not None,
            'configured': config is not None,
            'enabled': bool(config and config['enabled']),
            'bound': bool(config and config.get('openid')),
            'queue': queue,
            'rate': rate,
            'watch_revision': watch.get('revision') if isinstance(watch, dict) else None,
            'watch_error': watch.get('last_error') if isinstance(watch, dict) else None,
        }

    async def watch_loop(self, interval=None):
        interval = watch_site_updates.POLL_SECONDS if interval is None else interval
        while True:
            try:
                await self.poll_once()
            except Exception as error:
                LOG.warning('网站资料通知检查失败 (%s)', type(error).__name__)
            await asyncio.sleep(interval)

    async def drain_loop(self, interval=30):
        while True:
            try:
                await self.process_queue(1)
            except Exception as error:
                LOG.warning('通知队列发送失败 (%s)', type(error).__name__)
            await asyncio.sleep(interval)


def make_app(service, token):
    app = notify_http.create_app(service, token)

    async def lifecycle(app):
        tasks = [asyncio.create_task(service.watch_loop()),
                 asyncio.create_task(service.drain_loop())]
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await service.close()

    app.cleanup_ctx.append(lifecycle)
    return app


def load_qq_credentials():
    try:
        import qqbot
        values = qqbot.load_credentials()
    except Exception:
        return '', ''
    return values.get('QQ_APP_ID', ''), values.get('QQ_CLIENT_SECRET', '')


def main(argv=None):
    parser = argparse.ArgumentParser(description='RiftRef 本地通知服务')
    parser.add_argument('--check', action='store_true', help='只检查配置与队列，不监听端口')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        config = notify_store.load_config()
    except Exception:
        print('通知配置无效或权限不安全', file=sys.stderr)
        return 78
    service = NotifyService(notify_store.config_path(config['path']))
    if args.check:
        print(json.dumps(service.health(), ensure_ascii=False, sort_keys=True))
        return 0 if service.health()['ok'] else 78
    appid, secret = load_qq_credentials()
    service.appid, service.secret = appid, secret
    if not appid or not secret:
        LOG.warning('QQ 凭据不可用，通知会留在队列中')
    app = make_app(service, config['token'])
    try:
        web.run_app(app, host='127.0.0.1', port=config['port'],
                    shutdown_timeout=5, print=None)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
