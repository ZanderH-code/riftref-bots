#!/usr/bin/env python3
"""Validate locally by default; --apply synchronizes documented endpoints."""
import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
from urllib.parse import quote
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
COMMANDS = ('帮助', '查卡', '搜索', '中文', '英文')


class SyncError(Exception):
    pass


class PlatformFailure(Exception):
    def __init__(self, status=None, code=None):
        self.status = status if type(status) is int else None
        self.code = code if type(code) is int else None


def dry_run_plan(config):
    # Free-form descriptions may contain private text in a custom config.
    panels = json.loads(json.dumps(config['panels']))
    for entry in panels:
        for item in entry['panel']['items']:
            item['desc'] = '[redacted]'
    return {
        'lookup': [{'method': 'GET', 'path': '/v2/panels',
                    'params': {'scope': entry['scope'], 'limit': 50}} for entry in panels],
        'panels': [{'match_remark': entry['panel']['remark'],
                    'if_missing': {'method': 'POST', 'path': '/v2/panels', 'json': entry},
                    'if_changed': {'method': 'PUT', 'path': '/v2/panels/{panel_id}',
                                   'json': {'panel': entry['panel']}}} for entry in panels],
        'menu': {'method': 'PUT', 'path': '/v2/menu', 'json': {'menu': config['menu']}}
    }


def pairs_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SyncError('配置包含重复字段')
        result[key] = value
    return result


def exact(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise SyncError('配置字段无效')


def text(value, limit):
    if (not isinstance(value, str) or not value.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or sum(2 if ord(c) > 127 else 1 for c in value) > limit):
        raise SyncError('配置文本无效或超长')


def validate(config):
    exact(config, ('panels', 'menu'))
    panels = config['panels']
    if not isinstance(panels, list) or len(panels) != 2:
        raise SyncError('须配置两个全局面板')
    scopes, remarks = set(), set()
    for entry in panels:
        exact(entry, ('scope', 'target_type', 'panel'))
        scope = entry['scope']
        if scope not in ('group', 'c2c') or scope in scopes or entry['target_type'] != 'all':
            raise SyncError('面板场景或范围无效')
        scopes.add(scope)
        panel = entry['panel']
        exact(panel, ('remark', 'items'))
        text(panel['remark'], 255)
        if panel['remark'] != f'riftref-{scope}-global':
            raise SyncError('面板备注须为本项目固定标识')
        if panel['remark'] in remarks:
            raise SyncError('面板备注重复')
        remarks.add(panel['remark'])
        items = panel['items']
        if not isinstance(items, list) or len(items) != len(COMMANDS):
            raise SyncError('面板须包含' + str(len(COMMANDS)) + '项')
        for item, command in zip(items, COMMANDS):
            exact(item, ('type', 'name', 'desc'))
            if item['type'] != 'command' or item['name'] != command:
                raise SyncError('面板指令无效')
            text(item['name'], 14)
            text(item['desc'], 30)
    exact(config['menu'], ('items',))
    items = config['menu']['items']
    if not isinstance(items, list) or len(items) != len(COMMANDS):
        raise SyncError('菜单须包含' + str(len(COMMANDS)) + '项')
    for item, command in zip(items, COMMANDS):
        exact(item, ('type', 'name', 'send_message'))
        expected = command + (' ' if command in ('查卡', '搜索') else '')
        if item['type'] != 'send_message' or item['name'] != command or item['send_message'] != expected:
            raise SyncError('菜单指令无效')
        text(item['name'], 10)
    return config


def load_config(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return validate(json.load(stream, object_pairs_hook=pairs_object))
    except (OSError, UnicodeError, ValueError, TypeError):
        raise SyncError('无法读取或解析配置') from None


async def records(bot, scope):
    result, cursor, seen = [], '', set()
    while True:
        params = {'scope': scope, 'limit': 50}
        if cursor:
            params['cursor'] = cursor
        data = await bot.request('GET', '/v2/panels', params=params, retry_errors=False)
        # QQ can omit empty repeated/string fields in a terminal page.
        if data.get('is_end') is True:
            data = {'records': [], 'next_cursor': '', **data}
        if (not isinstance(data.get('records'), list) or type(data.get('is_end')) is not bool
                or not isinstance(data.get('next_cursor'), str)):
            raise SyncError('面板列表响应格式无效')
        result.extend(data['records'])
        next_cursor = data['next_cursor']
        if data['is_end']:
            if next_cursor:
                raise SyncError('面板分页状态不一致')
            return result
        if not next_cursor or next_cursor in seen:
            raise SyncError('面板分页游标无效')
        seen.add(next_cursor)
        cursor = next_cursor


async def sync(bot, config):
    # Inspect both scopes before any write; reject ambiguous or foreign targets.
    missing, updates = [], []
    for entry in config['panels']:
        existing = await records(bot, entry['scope'])
        if any(not isinstance(r, dict) or not isinstance(r.get('panel'), dict) for r in existing):
            raise SyncError('面板记录格式无效')
        matches = [r for r in existing if r['panel'].get('remark') == entry['panel']['remark']]
        if len(matches) > 1:
            raise SyncError('同一备注存在多个面板，停止同步')
        if not matches:
            missing.append(entry)
            continue
        record = matches[0]
        if record.get('scope') != entry['scope'] or record.get('target_type') != 'all':
            raise SyncError('同备注面板的场景或范围不符')
        panel_id = record.get('panel_id')
        if not isinstance(panel_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', panel_id):
            raise SyncError('已有面板 ID 无效，停止同步')
        actual = record['panel'].get('items')
        desired = entry['panel']['items']
        if not isinstance(actual, list):
            raise SyncError('已有面板条目无效，停止同步')
        changed = len(actual) != len(desired) or any(
            not isinstance(old, dict) or any(old.get(k) != v for k, v in new.items())
            or old.get('only_admin', False) is not False or bool(old.get('link'))
            for old, new in zip(actual, desired))
        if changed:
            updates.append((panel_id, entry['panel']))
    for entry in missing:
        await bot.request('POST', '/v2/panels', json=entry, retry_errors=False)
    for panel_id, panel in updates:
        await bot.request('PUT', '/v2/panels/' + quote(panel_id, safe=''), json={'panel': panel}, retry_errors=False)
    await bot.request('PUT', '/v2/menu', json={'menu': config['menu']}, retry_errors=False)


async def apply(config):
    import aiohttp
    import qqbot

    credentials = qqbot.load_credentials()
    appid, secret = credentials.get('QQ_APP_ID'), credentials.get('QQ_CLIENT_SECRET')
    if not appid or not secret:
        raise SyncError('缺少 QQ 凭据')

    class SafeBot(qqbot.Bot):
        async def response_data(self, resp, context='response'):
            try:
                data = await super().response_data(resp, context)
            except qqbot.QQError as error:
                raise PlatformFailure(error.status, error.code) from None
            except Exception:
                raise PlatformFailure(resp.status) from None
            print(f'HTTP status={resp.status} code={data.get("code") if type(data.get("code")) is int else None}')
            return data

    api = 'https://sandbox.api.sgroup.qq.com' if os.getenv('QQ_SANDBOX', '').lower() in ('1', 'true', 'yes') else qqbot.API
    bot = SafeBot(appid, secret, [], credentials=credentials, api=api)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as bot.session:
        await sync(bot, config)


def main(argv=None):
    parser = argparse.ArgumentParser(description='同步全局指令面板与单聊菜单，默认仅校验。')
    parser.add_argument('--config', type=Path, default=ROOT / 'deploy' / 'panels.json')
    parser.add_argument('--apply', action='store_true', help='实际同步；全局菜单会被完整覆盖')
    args = parser.parse_args(argv)
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        config = load_config(args.config)
        print('配置校验通过；PUT 全局单聊菜单会完整覆盖现有菜单。')
        if args.apply:
            asyncio.run(apply(config))
            print('同步完成。')
        else:
            print('dry-run：未读取凭据，未访问网络；自由描述字段已脱敏。')
            print(json.dumps(dry_run_plan(config), ensure_ascii=False, indent=2))
        return 0
    except PlatformFailure as error:
        print(f'HTTP status={error.status} code={error.code}', file=sys.stderr)
    except SyncError as error:
        print(str(error), file=sys.stderr)
    except Exception:
        print('HTTP status=None code=None' if args.apply else '配置处理失败；详情已隐藏。', file=sys.stderr)
    finally:
        logging.disable(previous_logging)
    return 1


if __name__ == '__main__':
    sys.exit(main())
