#!/usr/bin/env python3
"""Create and inspect the isolated notification configuration.

Secret values are written only to the owner-only file.  Every command output
is deliberately limited to paths and booleans.
"""
import argparse
import json
from pathlib import Path
import secrets
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import notify_store


def _config(path, *, token=None, openid='', bind_code=None, port=8765, enabled=False):
    return {'token': token or secrets.token_urlsafe(32),
            'openid': openid,
            'bind_code': secrets.token_urlsafe(18) if bind_code is None else bind_code,
            'port': port,
            'enabled': enabled}


def command_init(args):
    path = notify_store.config_path(args.path)
    if path.exists() and not args.force:
        print(f'通知配置已存在，未修改：{path}', file=sys.stderr)
        return 1
    if path.exists():
        try:
            notify_store.load_config(path)
        except notify_store.ConfigError:
            print('现有通知配置无效或权限不安全，拒绝覆盖', file=sys.stderr)
            return 1
    config = _config(path, port=args.port, enabled=args.enable)
    stored = notify_store.write_config(config, path)
    print(f'已创建通知配置：{stored["path"]}')
    print('令牌和绑定码只保存在该 0600 文件中；请直接打开文件查看，不要粘贴到聊天。')
    print('默认未启用；确认后将该文件中的 RIFTREF_NOTIFY_ENABLED 改为 1。')
    return 0


def command_status(args):
    path = notify_store.config_path(args.path)
    payload = {'path': str(path), 'exists': path.exists(), 'valid': False,
               'token_configured': False, 'openid_configured': False,
               'bind_code_configured': False, 'enabled': False, 'port': None}
    code = 0
    if path.exists():
        try:
            config = notify_store.load_config(path)
        except notify_store.ConfigError:
            payload['error'] = '配置无效或权限不安全'
            code = 1
        else:
            payload.update({
                'valid': True,
                'token_configured': bool(config['token']),
                'openid_configured': bool(config['openid']),
                'bind_code_configured': bool(config['bind_code']),
                'enabled': config['enabled'],
                'port': config['port'],
            })
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code


def command_reset_bind(args):
    path = notify_store.config_path(args.path)
    try:
        config = notify_store.load_config(path)
    except notify_store.ConfigError:
        print('通知配置无效或不存在', file=sys.stderr)
        return 1
    config['openid'] = ''
    config['bind_code'] = secrets.token_urlsafe(18)
    notify_store.write_config(config, path)
    print(f'已解除通知绑定并生成新绑定码：{path}')
    print('新绑定码只保存在该 0600 文件中；请直接打开文件查看。')
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description='RiftRef 本地通知配置工具')
    parser.add_argument('--path', help='配置文件路径（默认 $RIFTREF_NOTIFY_CONFIG 或 ~/.config/...）')
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init', help='创建通知配置')
    init.add_argument('--force', action='store_true', help='覆盖有效配置；会重新生成令牌并解除绑定')
    init.add_argument('--port', type=int, default=8765)
    init.add_argument('--enable', action='store_true', help='创建后立即启用')
    init.set_defaults(handler=command_init)
    status = sub.add_parser('status', help='只显示配置状态，不显示任何密钥')
    status.set_defaults(handler=command_status)
    reset = sub.add_parser('reset-bind', help='解除绑定并生成新绑定码')
    reset.set_defaults(handler=command_reset_bind)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError, notify_store.NotifyError):
        print('通知配置操作失败', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
