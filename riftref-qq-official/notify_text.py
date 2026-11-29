"""Validation and formatting shared by the notification service and the bot.

Only plain text leaves this module.  Length limits are byte based because QQ
counts UTF-8 bytes, and every truncation cuts on a character boundary.
"""
import hashlib
import re
from urllib.parse import urlsplit

MAX_TITLE = 120
MAX_BODY = 1400
MAX_URL = 500
MAX_KEY = 200
MESSAGE_LIMIT = 1800
CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')


class InvalidNotification(ValueError):
    """The caller supplied a notification that cannot be sent."""


def truncate_utf8(text, limit):
    raw = text.encode('utf-8')
    if len(raw) <= limit:
        return text
    return raw[:max(0, limit)].decode('utf-8', 'ignore')


def _text(value, field, limit, required=False):
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise InvalidNotification(f'{field} 必须是字符串')
    value = CONTROL_RE.sub('', value).replace('\r\n', '\n').replace('\r', '\n').strip()
    if required and not value:
        raise InvalidNotification(f'{field} 不能为空')
    if len(value.encode('utf-8')) > limit:
        value = truncate_utf8(value, limit).rstrip()
    return value


def validate_url(value):
    if value in (None, ''):
        return ''
    if not isinstance(value, str):
        raise InvalidNotification('url 必须是字符串')
    value = value.strip()
    if len(value) > MAX_URL:
        raise InvalidNotification('url 过长')
    parsed = urlsplit(value)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or any(ch.isspace() for ch in value)):
        raise InvalidNotification('url 必须是无凭据的 https 地址')
    return value


def normalize_item(payload):
    """Return the safe, size-limited fields stored in the queue."""
    if not isinstance(payload, dict):
        raise InvalidNotification('通知必须是 JSON 对象')
    title = _text(payload.get('title'), 'title', MAX_TITLE)
    body = _text(payload.get('body'), 'body', MAX_BODY, required=True)
    url = validate_url(payload.get('url'))
    key = _text(payload.get('key'), 'key', MAX_KEY)
    if not key:
        digest = hashlib.sha256(
            (title + '\n' + body + '\n' + url).encode('utf-8')).hexdigest()
        key = 'auto:' + digest
    return {'title': title or 'RiftRef 网站更新', 'body': body,
            'url': url, 'key': key}


def format_item(item, index=None, total=None):
    """Render a queued item as one QQ text message of at most 1800 bytes."""
    heading = item.get('title') or 'RiftRef 网站更新'
    if index is not None and total is not None:
        heading = f'{heading}（{index}/{total}）'
    prefix = '【RiftRef 网站通知】'
    lines = [prefix + heading, item.get('body', '')]
    if item.get('url'):
        lines.append(item['url'])
    text = '\n'.join(line for line in lines if line).strip()
    marker = '\n（内容过长，已截断）'
    if len(text.encode('utf-8')) > MESSAGE_LIMIT:
        text = truncate_utf8(
            text, MESSAGE_LIMIT - len(marker.encode('utf-8'))).rstrip() + marker
    return text


def build_site_update(revision, previous=None, reference_version=None,
                      asset_version=None, rollback=False):
    """Build an automatic website-update notification.

    ``rollback`` only changes the wording.  Callers decide whether a new
    revision is one that was seen before and therefore a rollback.
    """
    revision = _text(revision, 'revision', 80, required=True)
    previous = _text(previous, 'previous', 80)
    title = 'RiftRef 网站资料已回退' if rollback else 'RiftRef 网站资料已更新'
    lines = [f'当前资料版本：{revision}']
    if rollback and previous:
        lines[0] = f'资料版本已从 {previous} 回退到 {revision}'
    elif previous:
        lines[0] += f'（上一版本：{previous}）'
    details = []
    if reference_version:
        details.append(f'规则版本：{_text(reference_version, "reference", 80)}')
    if asset_version:
        details.append(f'卡牌数据：{_text(asset_version, "asset", 80)}')
    if details:
        lines.append('；'.join(details))
    lines.append('请到 https://riftref.org/ 查看最新规则、FAQ 与勘误。')
    body = '\n'.join(lines)
    return {'title': title, 'body': body,
            'url': 'https://riftref.org/',
            'key': f'site:{revision}'}
