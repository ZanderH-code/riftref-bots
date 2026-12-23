import argparse
import asyncio
import ipaddress
import json
import base64
import hashlib
import logging
import os
from pathlib import Path
import random
import re
import secrets
import shlex
import stat
import tempfile
import time
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from collections import OrderedDict
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import urlopen

from model_router import (ModelFailure, ModelRouter, configure_model_efforts,
                          normalize_fallback_models, normalize_reasoning_effort,
                          normalize_reasoning_policies)
from referee import clean

import aiohttp
from referee import (load_sources, Judge, expand_glossary, retrieve_multi_source_evidence,
                    CitationAnswer, citation_records, clean_model_markdown, valid_source_url,
                    semantic_layer_timeout, INITIAL_EVIDENCE_LIMIT)
from riftsearch import (search as migrated_search,
                        mentioned_ambiguous_cards as migrated_ambiguous_cards,
                        mentioned_ambiguous_card_groups as migrated_ambiguous_card_groups,
                        DATA as MIGRATED_DATA, DATA_SOURCE as MIGRATED_DATA_SOURCE)
from interaction_log import InteractionLog
import notify_sender
import notify_store
from card_mentions import (correct_unique_homophones, resolve_mentions, is_strong_card_position, looks_like_unknown_card_name,
                           can_skip_semantic_recognition, has_unresolved_card_position)
from card_semantics import merge_semantic_mentions
from riftref_core.followup import format_context, is_followup, previous_exchanges

LOG = logging.getLogger('riftref')


def data_source_log_line(source):
    if source.get('kind') == 'external':
        return f"资料来源: external revision={source.get('revision')}"
    return '资料来源: builtin'

CARD_CODES = frozenset(card['publicCode'].casefold() for card in MIGRATED_DATA['cards']
                       if isinstance(card.get('publicCode'), str) and card['publicCode'])
API = 'https://api.sgroup.qq.com'
AUTH_API = 'https://bots.qq.com'
URL_RE = re.compile(r'https?://[^\s<>。！？；，、]+')
SEMANTIC_UNCERTAINTY_NOTICE = ('本次未能确认问题中是否提到具体卡牌；若涉及卡牌，请发送完整卡名或卡号后重新提问。')
STATE_FILE = Path(os.getenv('XDG_STATE_HOME', str(Path.home() / '.local' / 'state'))) / 'riftref-qq-official' / 'status.json'


class FatalConfigurationError(Exception):
    pass


class FatalGatewayError(Exception):
    pass


class QQError(RuntimeError):
    """Only safe metadata: never retain response bodies, headers or URLs."""
    def __init__(self, status, code=None, retry_after=0, message=''):
        self.status = status
        self.code = code if isinstance(code, int) else None
        self.message = message
        self.retry_after = min(300, max(0, retry_after))
        super().__init__(f'QQ HTTP {status}, code={self.code}' + (f', message={message}' if message else ''))


class CardMaterialError(RuntimeError):
    def __init__(self, stage, error):
        self.stage = stage
        self.exception_type = type(error).__name__
        self.status = getattr(error, 'status', None)
        self.code = getattr(error, 'code', None)
        self.storage_code = getattr(error, 'storage_code', None)
        self.message = getattr(error, 'message', None) or str(error) or '(no message)'
        traceback = error.__traceback__
        self.frames = ()
        if traceback:
            frames = []
            while traceback:
                frames.append((traceback.tb_frame.f_code.co_filename, traceback.tb_lineno,
                               traceback.tb_frame.f_code.co_name))
                traceback = traceback.tb_next
            self.frames = tuple(frames)
        super().__init__(f'{stage}: {self.exception_type}')


def backoff(attempt, retry_after=0):
    return min(300, max(retry_after, min(120, 2 ** min(attempt, 7)) + random.random()))


def split_text(text, limit=1800):
    """Split on message boundaries while keeping each URL intact."""
    if not text:
        return ['（无回复内容）']

    url_pattern = re.compile(r'https?://[^\s<>。！？；，、]+')

    def byte_len(value):
        return len(value.encode('utf-8'))

    def split_long(value):
        # Protect URLs while splitting at sentence endings, including Chinese
        # punctuation that is not followed by whitespace.
        urls = []
        def protect_url(match):
            urls.append(match.group())
            return f'\x00URL{len(urls)-1}\x00'
        protected = url_pattern.sub(protect_url, value)
        sentences = re.split(r'(?<=[。！？.!?])|(?<=\n)', protected)
        sentences = [re.sub(r'\x00URL(\d+)\x00', lambda m: urls[int(m.group(1))], part)
                     for part in sentences]

        result, current = [], ''
        for sentence in sentences:
            if byte_len(sentence) <= limit:
                parts = [sentence]
            else:
                atoms = []
                pos = 0
                for match in url_pattern.finditer(sentence):
                    atoms.extend(sentence[pos:match.start()])
                    atoms.append(match.group())
                    pos = match.end()
                atoms.append(sentence[pos:])
                parts, piece_buffer = [], ''
                for atom in atoms:
                    pieces = [atom] if url_pattern.fullmatch(atom) else list(atom)
                    for piece in pieces:
                        if piece_buffer and byte_len(piece_buffer + piece) > limit:
                            parts.append(piece_buffer)
                            piece_buffer = ''
                        piece_buffer += piece
                if piece_buffer:
                    parts.append(piece_buffer)
            for part in parts:
                if current and byte_len(current + part) > limit:
                    result.append(current)
                    current = ''
                current += part
        if current:
            result.append(current)
        return result

    # Keep lines intact where possible; oversized lines fall back to sentences.
    lines = [line for line in re.findall(r'.*?(?:\n|$)', text) if line]
    chunks, current = [], ''
    for line in lines:
        parts = split_long(line) if byte_len(line) > limit else [line]
        for part in parts:
            if current and byte_len(current + part) > limit:
                chunks.append(current)
                current = ''
            current += part
    if current:
        chunks.append(current)
    return chunks or ['（无回复内容）']


def truncate_reply_chunk(chunk):
    marker='\n（内容过长，已截断）'
    budget=1800-len(marker.encode('utf-8'))
    truncated=chunk.encode('utf-8')[:budget].decode('utf-8','ignore')
    for url in URL_RE.findall(chunk):
        if url not in truncated:
            position=truncated.find(url[:min(len(url),max(1,len(url)//2))])
            if position>=0:
                truncated=truncated[:position]
    return truncated.rstrip()+marker


def normalize_card_query(value):
    """Remove decorative punctuation and symbols while retaining name boundaries."""
    value = unicodedata.normalize('NFKC', value)
    return ' '.join(''.join('' if unicodedata.category(ch)[0] in ('P', 'S', 'C') else ch
                            for ch in value).split())


def normalize_panel_command(content):
    """Normalize panel commands without converting obvious natural-language questions."""
    text = content.strip()
    if text.startswith('/'):
        candidate = text[1:].lstrip()
        if (candidate.casefold() == 'help' or candidate in ('帮助', '中文', '英文', '双语')
                or re.match(r'^(查卡|搜索)(?:\s|$)', candidate)
                or re.match(r'^(查卡|搜索)[^\s]', candidate)):
            text = candidate
    for prefix in ('查卡', '搜索'):
        if text.startswith(prefix) and len(text) > len(prefix) and not text[len(prefix)].isspace():
            suffix = text[len(prefix):]
            if (not (prefix == '查卡' and suffix.startswith('牌'))
                    and not re.search(r'[?？。！!]|(?:什么|怎么|如何|能否|可以|是不是|吗|么|为何|为什么)', suffix)):
                text = prefix + ' ' + suffix
            break
    return text


def card_query_language(query):
    match = re.match(r'^(中文|英文|双语|zh|en)(?:\s+|$)', query.strip(), re.I)
    if match:
        language = {'zh': '中文', 'en': '英文'}.get(match.group(1).lower(), match.group(1))
        return language, query.strip()[match.end():].strip()
    if re.search(r'[㐀-鿿]', query):
        return '中文', query.strip()
    if re.fullmatch(r'[A-Za-z]{2,5}-\d+[A-Za-z]?(?:/\d+)?', query.strip()):
        return '中文', query.strip()
    return '英文', query.strip()


def card_image_choice(selected, english, label):
    """Choose the image for a display language, then fall back to the other one."""
    if label == '中文':
        primary = selected if selected.get('sourceLanguage') == 'zh-CN' else {}
        primary_label = '中文'
        alternate, alternate_label = english or {}, '英文'
    else:
        primary = english or {}
        primary_label = '英文'
        alternate = selected if selected.get('sourceLanguage') == 'zh-CN' else {}
        alternate_label = '中文'
    image = primary.get('imageUrl')
    if image:
        return image, primary_label
    return alternate.get('imageUrl'), alternate_label


def render_card(card, language, details=None):
    language = {'zh': '中文', 'en': '英文', 'both': '双语'}.get(language, language)
    selected = next((c for c in MIGRATED_DATA['cards'] if c.get('publicCode') == card.get('code')), None)
    if not selected:
        image = card.get('image_url')
        return {**card, 'language': language, 'image_urls': [image] if image else [],
                'image_labels': [language] if image else []}
    english = next((c for c in MIGRATED_DATA['en_cards'] if c.get('id') == selected.get('id')), {})
    if not english.get('abilityText') and selected.get('englishAbilityText'):
        english = {**english, 'abilityText': selected['englishAbilityText']}
    languages = ('中文', '英文') if language == '双语' else (language,)
    blocks, images, image_labels = [], [], []
    for label in languages:
        actual = label
        source = selected if label == '中文' else english
        if label == '中文' and (selected.get('sourceLanguage') != 'zh-CN' or not selected.get('abilityText')):
            source, actual = english or selected, '英文'
        if label == '英文' and not english.get('abilityText'):
            source, actual = selected, '中文' if selected.get('sourceLanguage') == 'zh-CN' else '英文'
        if not source:
            source, actual = selected, '中文' if selected.get('sourceLanguage') == 'zh-CN' else '英文'
        detail = (details or {}).get(actual)
        related = (detail or {}).get('related', {})
        current = related.get('currentOfficialText')
        entry = next((x for x in related.get('errata', []) if (x.get('sourceId') or x.get('id')) == related.get('currentOfficialTextSourceId')), None)
        types = '、'.join(source.get('cardTypes', [])) or '资料缺失'
        text = (detail or {}).get('card', {}).get('abilityText') or source.get('abilityText') or ''
        if current and entry:
            date = (entry.get('effectiveAt') or entry.get('updatedAt') or '')[:10]
            text = clean(current, 'zh' if actual == '中文' else 'en')
            effect = f'【{actual}·当前勘误】\n{text}\n来源：{entry.get("sourceTitle") or entry.get("title") or related.get("currentOfficialTextSourceId")}' + (f'（{date}）' if date else '') + '\n卡图可能仍显示旧文本，以此勘误为准。'
        else:
            effect = f'【{actual}·卡库文本】\n{clean(text, "zh" if actual == "中文" else "en") or "暂无效果文字"}'
            if detail is not None and (related.get('errata') or current or selected.get('hasErrata')):
                effect += '\n此卡关联勘误，请打开来源核对完整修订文本。'
        image, image_label = card_image_choice(selected, english, label)
        if not image:
            effect += f'\n{label}卡图暂缺，请打开卡牌页面查看。'
        elif image_label != label:
            effect += f'\n{label}卡图暂缺，改用{image_label}卡图。'
        if image and image not in images:
            images.append(image)
            image_labels.append(image_label)
        tags = ' '.join(source.get('tags', []))
        effect_prefix = f'暂无{label}文本，以下为{actual}。\n' if actual != label else ''
        blocks.append(f'【{label}】\n卡牌类型：{types}\n效果文本：\n{effect_prefix}{effect}' + (f'\n标签：{tags}' if tags else ''))
    other = sorted({c.get('publicCode') for c in MIGRATED_DATA['cards'] if c.get('name') == selected.get('name') and c.get('publicCode') and c.get('publicCode') != selected.get('publicCode')})
    suffix = ('\n其他印刷编号：' + '、'.join(other)) if other else ''
    if language == '双语' and images:
        suffix += '\n卡图顺序：' + '、'.join(image_labels) + '。'
    title = selected.get('name', '')
    english_name = selected.get('englishName') or english.get('name', '')
    heading = title + (' / ' + english_name if english_name and english_name != title else '')
    return {**card, 'title': heading, 'text': '\n\n'.join(blocks) + suffix, 'language': language,
            'orientation': selected.get('orientation', 'portrait'),
            'image_url': images[0] if images else None, 'image_urls': images,
            'image_labels': image_labels}


_CARD_DETAIL_CACHE = OrderedDict()
_CARD_DETAIL_CACHE_TTL = 600.0
_CARD_DETAIL_CACHE_MAX = 512


async def enrich_card(card, language):
    selected = next((c for c in MIGRATED_DATA['cards'] if c.get('publicCode') == card.get('code')), None)
    if not selected:
        return render_card(card, language)
    async def get_detail(label):
        cache_key = (selected['id'], label)
        now = time.monotonic()
        hit = _CARD_DETAIL_CACHE.get(cache_key)
        if hit is not None:
            expires_at, cached_val = hit
            if expires_at > now:
                _CARD_DETAIL_CACHE.move_to_end(cache_key)
                return cached_val
            _CARD_DETAIL_CACHE.pop(cache_key, None)
        directory = 'card-details.zh-CN' if label == '中文' else 'card-details'
        url = 'https://riftref.org/data/' + directory + '/' + quote(selected['id'], safe='') + '.json'
        def fetch():
            try:
                with urlopen(url, timeout=3) as response:
                    detail = json.load(response)
                if detail.get('card', {}).get('id') == selected['id'] and isinstance(detail.get('related'), dict):
                    return detail
            except (OSError, ValueError, TypeError, KeyError):
                pass
            return None
        detail = await asyncio.to_thread(fetch)
        if detail is not None:
            _CARD_DETAIL_CACHE[cache_key] = (time.monotonic() + _CARD_DETAIL_CACHE_TTL, detail)
            _CARD_DETAIL_CACHE.move_to_end(cache_key)
            while len(_CARD_DETAIL_CACHE) > _CARD_DETAIL_CACHE_MAX:
                _CARD_DETAIL_CACHE.popitem(last=False)
        return detail
    labels = ('中文', '英文') if language in ('双语', 'both') else (('中文',) if language in ('中文', 'zh') else ('英文',))
    values = await asyncio.gather(*(get_detail(label) for label in labels))
    return render_card(card, language, dict(zip(labels, values)))


def card_candidate_label(card):
    title = card.get('title', '')
    english = card.get('englishName', '')
    if not english:
        catalog = next((c for c in MIGRATED_DATA['cards'] if c.get('publicCode') == card.get('code')), {})
        english = catalog.get('englishName', '')
    if english and english.casefold() != title.casefold() and english not in title:
        title += ' / ' + english
    return f"{title} [{card.get('code', '')}]"


CANDIDATE_PAGE_SIZE = 5
CANDIDATE_IMAGE_HOSTS = frozenset({'cdn.playloltcg.com', 'cmsassets.rgpub.io'})
CANDIDATE_COS_THUMB = '?imageMogr2/thumbnail/144x/format/jpg/quality/60/strip'
CANDIDATE_SANITY_THUMB = {'w': '144', 'q': '60', 'fm': 'jpg'}


def thumbnail_url(url):
    """Return a small JPEG rendition URL for a trusted card image host."""
    if not valid_https_url(url):
        return None
    parsed = urlsplit(url)
    host = (parsed.hostname or '').casefold()
    if host == 'cdn.playloltcg.com':
        if parsed.query:
            return None
        return url + CANDIDATE_COS_THUMB
    if host == 'cmsassets.rgpub.io':
        pairs = [(key, value) for key, value in
                 parse_qsl(parsed.query, keep_blank_values=True)
                 if key not in CANDIDATE_SANITY_THUMB]
        pairs.extend(CANDIDATE_SANITY_THUMB.items())
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                           urlencode(pairs), parsed.fragment))
    return None


def candidate_page_count(results, size=CANDIDATE_PAGE_SIZE):
    return max(1, (len(results) + size - 1) // size)


def candidate_page(results, page, size=CANDIDATE_PAGE_SIZE):
    """Return (this page's slice, global start index, total page count)."""
    pages = candidate_page_count(results, size)
    page = max(1, min(int(page), pages))
    start = (page - 1) * size
    return list(results[start:start + size]), start, pages


def candidate_catalog_card(item):
    if not isinstance(item, dict) or item.get('kind') != 'Card':
        return None
    code = item.get('code')
    if not isinstance(code, str) or not code:
        return None
    return next((card for card in MIGRATED_DATA['cards']
                 if card.get('publicCode') == code), None)


def candidate_display_name(item, card):
    chinese = str((card or {}).get('name') or item.get('title') or '')
    english = str((card or {}).get('englishName') or item.get('englishName') or '')
    if english and english.casefold() != chinese.casefold() and english not in chinese:
        return chinese + ' / ' + english if chinese else english
    return chinese or english


def candidate_english_card(card):
    return next((entry for entry in (MIGRATED_DATA.get('en_cards') or [])
                 if entry.get('id') == card.get('id')), {})


def candidate_thumbnail(card, language='中文'):
    if not isinstance(card, dict):
        return None, None
    english = candidate_english_card(card)
    label = '英文' if language == '英文' else '中文'
    for wanted in (label, '英文' if label == '中文' else '中文'):
        image, _ = card_image_choice(card, english, wanted)
        url = thumbnail_url(image)
        if url:
            size = '#67px #48px' if card.get('orientation') == 'landscape' else '#48px #67px'
            return url, size
    return None, None


def candidate_text_label(item):
    if not isinstance(item, dict):
        return str(item)
    if item.get('kind') == 'Card':
        return card_candidate_label(item)
    title = str(item.get('title') or '资料')
    snippet = re.sub(r'\s+', ' ', str(item.get('text') or '')).strip()
    return title + ('：' + snippet[:36] if snippet else '')


def candidate_markdown(results, page, scene, prompt, thumbnails=True, language='中文'):
    """Probe-A paged markdown: global numbers, inline thumbnails, plain fallbacks."""
    items, start, pages = candidate_page(results, page)
    lines = []
    for offset, item in enumerate(items):
        number = start + offset + 1
        card = candidate_catalog_card(item)
        if card is not None:
            code = card.get('publicCode') or item.get('code') or ''
            label = escape_markdown(candidate_display_name(item, card) + (f' [{code}]' if code else ''))
            url, size = candidate_thumbnail(card, language) if thumbnails else (None, None)
            lines.append(f'{number}\\. ' + (f'![缩略 {size}]({url}) ' if url else '') + label)
        else:
            lines.append(f'{number}\\. {escape_markdown(candidate_text_label(item))}')
    body = escape_markdown(prompt).rstrip()
    if scene == 'group':
        guidance = '点按钮后确认 @机器人并发送。'
        if guidance not in body:
            body = guidance + ('\n' + body if body else '')
    return body + ('\n' if body and lines else '') + '\n'.join(lines)


def candidate_markdown_payload(results, page, scene, prompt, thumbnails=True, language='中文'):
    content = candidate_markdown(results, page, scene, prompt, thumbnails=thumbnails,
                                 language=language)
    payload = {'content': content}
    if '![' in content:
        payload['force_verify_image_resource'] = True
    return payload


def candidate_prompt_prefix(result):
    """Keep the lead text from a handler result and drop its numbered list."""
    lines = str(result).split('\n')
    for index, line in enumerate(lines):
        if re.match(r'\s*[1-9]\d*\.(?:\s|$)', line):
            return '\n'.join(lines[:index]).rstrip()
    return str(result).rstrip()


def candidate_page_text(results, page, scene, allow_zero=False):
    """Plain-text page fallback used when the image markdown is rejected."""
    items, start, pages = candidate_page(results, page)
    page = max(1, min(int(page), pages))
    manual = '群聊请 @机器人并回复编号。' if scene == 'group' else '请回复编号。'
    lines = [manual]
    if allow_zero:
        lines.append('0. 这不是卡牌，按原问题继续')
    for offset, item in enumerate(items):
        lines.append(f'{start + offset + 1}. {candidate_text_label(item)}')
    if page < pages:
        lines.append(f'发送 翻页 {page + 1} 查看下一页')
    return '\n'.join(lines)


def candidate_page_command(content):
    match = re.fullmatch(r'翻页\s*(\d+)', str(content).strip()) if isinstance(content, str) else None
    return int(match.group(1)) if match else None


def candidate_page_prompt(pending):
    if pending.get('mention_flow') or pending.get('flow') == 'question':
        name = pending.get('group_name', '')
        return (f'「{name}」对应多张卡牌，请在两分钟内选择：' if name
                else '请在两分钟内选择候选卡牌：')
    if pending.get('question'):
        return f'「{pending["question"]}」的候选，请在两分钟内选择：'
    return '请在两分钟内选择候选：'


def candidate_keyboard(results, scene, allow_zero=False, page=1, nonce=None):
    items, start, pages = candidate_page(results, page)
    page = max(1, min(int(page), pages))
    buttons = []
    if allow_zero:
        buttons.append({'id': 'candidate_0',
                        'render_data': {'label': '0 都不是', 'visited_label': '0 都不是', 'style': 1},
                        'action': {'type': 2, 'permission': {'type': 2}, 'data': '0',
                                   'enter': scene == 'c2c', 'reply': False,
                                   'unsupport_tips': '请手动回复 0'}})
    for offset, item in enumerate(items):
        number = start + offset + 1
        label = f'{number} {item.get("title", "")}'[:10]
        buttons.append({'id': f'candidate_{number}',
                        'render_data': {'label': label, 'visited_label': label, 'style': 1},
                        'action': {'type': 2, 'permission': {'type': 2}, 'data': str(number),
                                   'enter': scene == 'c2c', 'reply': False,
                                   'unsupport_tips': '请手动回复编号'}})
    rows = [{'buttons': buttons[i:i + 5]} for i in range(0, len(buttons), 5)]
    if pages > 1:
        def paging_button(label, target, ident):
            if isinstance(nonce, str) and re.fullmatch(r'[0-9a-f]{8}', nonce):
                action = {'type': 1, 'permission': {'type': 2},
                          'data': f'pg:{target}:{nonce}',
                          'unsupport_tips': f'请发送 翻页 {target}'}
            else:
                action = {'type': 2, 'permission': {'type': 2},
                          'data': f'翻页 {target}', 'enter': scene == 'c2c',
                          'reply': False,
                          'unsupport_tips': f'请手动发送 翻页 {target}'}
            return {'id': ident,
                    'render_data': {'label': label, 'visited_label': label, 'style': 1},
                    'action': action}
        paging = []
        if page > 1:
            paging.append(paging_button('上一页', page - 1, 'candidate_prev'))
        paging.append(paging_button(f'{page}/{pages}', page, 'candidate_page'))
        if page < pages:
            paging.append(paging_button('下一页', page + 1, 'candidate_next'))
        rows.append({'buttons': paging})
    return {'content': {'rows': rows}}


def card_heading(card):
    code = card.get('code', '')
    return '【' + card.get('title', '') + '】' + code


def meaningful_search_query(value):
    value = re.sub(r'<\s*(script|style)\b[^>]*>.*?<\s*/\s*\1\s*>', ' ', value,
                   flags=re.I | re.S)
    value = re.sub(r'<[^>]*>', ' ', value)
    tokens = re.findall(r'[a-zA-Z]{2,}|\d+(?:\.\w+)*|[一-鿿]+', value)
    return bool(tokens)


def without_urls(text):
    return re.sub(r'https?://[^\s<>。！？；，、]+', '[链接已省略]', text)


def sanitize_outbound(text):
    return re.sub(r'[\x00-\x09\x0b\x0c\x0e-\x1f\x7f-\x9f]', '', str(text or ''))


def reply_limit(key):
    if isinstance(key, tuple) and key and key[0].endswith('_INTERACTION'):
        return 3
    return 4 if isinstance(key, tuple) and key and key[0].startswith('C2C_') else 5


def reply_reference(key, msgid):
    return {'event_id' if key[0].endswith('_INTERACTION') else 'msg_id': msgid}


def notification_command(content):
    if content == '/通知':
        return 'notify', ''
    if content == '/通知绑定':
        return 'bind', ''
    if content.startswith('/通知绑定'):
        argument = content[len('/通知绑定'):].strip()
        if argument and not argument.startswith('/'):
            return 'bind', argument
    return None, None


HELP_TEXT = ('可用：查卡 卡名、搜索 关键词或规则编号，或直接提问。\n'
             '查卡：输入中文名、英文名或卡号，例如“查卡 金克丝 爆破狂人”或“查卡 OGN-030/298”。\n'
             '查规则：例如“搜索 424.1”或“搜索 眩晕”。\n'
             '直接提问：例如“眩晕的单位能移动吗？”，请尽量说明卡名和局面。\n'
             '语言切换：查卡后两分钟内发送“中文”“英文”或“双语”。\n'
             '问题反馈：发送“bug 问题描述”记录问题与上下文，便于后续修复。\n'
             '出现候选时：群聊请再次 @机器人并回复编号；私聊直接回复编号。候选两分钟后失效。候选较多时点 下一页 或发送 翻页 N。\n'
             '群聊发送指令时请确认已 @机器人。\n'
             '回复受平台时限限制，长回复可能分段或截断。请核对来源，复杂情况请咨询裁判。')


HELP_BUTTON_TEXT = ('可用：查卡、搜索规则与资料，或直接提问。\n'
                    '请核对来源，复杂情况请咨询裁判。')


def card_guidance(card, scene, keyboard=False, mode='command'):
    if keyboard:
        return '点按钮后确认 @机器人并发送。' if scene == 'group' and mode == 'command' else ''
    code = card.get('code', '')
    if not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,40}(?:/[A-Za-z0-9-]{1,20})?', code):
        code = '卡号'
        note = '（将卡号换成上方编号）'
    else:
        note = ''
    mention = '群聊请 @机器人。' if scene == 'group' else ''
    return f'切换卡面：发送“查卡 英文 {code}”，英文可改为中文或双语。{note}{mention}'


def card_with_guidance(card, scene, keyboard=False, mode='command'):
    guide = card_guidance(card, scene, keyboard, mode)
    return {**card, 'text': guide + '\n' + card.get('text', '')} if guide else card


def help_keyboard(scene):
    rows = [
        [('查卡', '查卡 ', False), ('金克丝', '查卡 金克丝 爆破狂人', True), ('卡号示例', '查卡 OGN-030/298', True)],
        [('搜索', '搜索 ', False), ('规则 424.1', '搜索 424.1', True), ('搜索眩晕', '搜索 眩晕', True)],
        [('裁定示例', '眩晕的单位能移动吗？', True)],
        [('中文', '中文', True), ('英文', '英文', True), ('帮助', '帮助', True)],
    ]
    return {'content': {'rows': [{'buttons': [
        {'id': f'help_{row_index}_{index}',
         'render_data': {'label': label, 'visited_label': label, 'style': 1},
         'action': {'type': 2, 'permission': {'type': 2}, 'data': data,
                    'enter': bool(send and scene == 'c2c'), 'reply': False,
                    'unsupport_tips': '请手动输入帮助指令'}}
        for index, (label, data, send) in enumerate(row)]}
        for row_index, row in enumerate(rows)]}}


def card_keyboard(card, mode='command', scene='group'):
    code = card.get('code', '')
    if not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9-]{1,40}(?:/[A-Za-z0-9-]{1,20})?', code):
        return None
    language = card.get('language')
    if language in ('双语', 'both'):
        targets = [('zh', '中文'), ('en', 'English')]
    elif language in ('en', '英文'):
        targets = [('zh', '中文'), ('both', '双语')]
    else:
        targets = [('en', 'English'), ('both', '双语')]
    buttons = []
    for target, label in targets:
        data = f'lang:{target}:{code}' if mode == 'callback' else f'查卡 {dict(zh="中文", en="英文", both="双语")[target]} {code}'
        if len(data.encode('utf-8')) > 200 or len(label) > 10:
            return None
        action = {'type': 1 if mode == 'callback' else 2, 'permission': {'type': 2},
                  'data': data, 'unsupport_tips': '请发送“查卡 卡名”切换语言'}
        if mode == 'command':
            action['enter'] = scene == 'c2c'
        buttons.append({'id': f'language_{target}',
                        'render_data': {'label': label, 'visited_label': label, 'style': 1},
                        'action': action})
    return {'content': {'rows': [{'buttons': buttons}]}}


def escape_markdown(text):
    """Render card data literally, including punctuation at the start of lines."""
    text = sanitize_outbound(text).replace('\\', r'\\').replace('`', r'\`')
    text = re.sub(r'(?m)^(\s*)([-+*#>])(?=\s)', r'\1\\\2', text)
    text = re.sub(r'(?m)^(\s*\d+)\.(?=\s)', r'\1\\.', text)
    text = re.sub(r'([*_])([^\n]*?)\1', r'\\\1\2\\\1', text)
    return re.sub(r'(!?\[[^\]\n]*\])\(([^\n)]*)\)', lambda m: re.sub(r'([\[\]()])', r'\\\1', m.group()), text)


def valid_https_url(value):
    if not isinstance(value, str) or not value or len(value)>1024 or re.search(r'[\s<>\\()]', value):
        return False
    try:
        parsed=urlsplit(value)
        return parsed.scheme.lower()=='https' and bool(parsed.hostname) and not parsed.username and not parsed.password
    except ValueError:
        return False


def valid_media_upload_url(value):
    """Validate a QQ presigned upload URL without the 1024-char card limit."""
    if (not isinstance(value, str) or not value or len(value) > 4096
            or re.search(r'[\s<>\\()\x00-\x1f\x7f]', value)):
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme.lower() == 'https' and bool(parsed.hostname)
                and not parsed.username and not parsed.password)
    except ValueError:
        return False


def card_needs_media(card):
    images = [url for url in dict.fromkeys(
        card.get('image_urls') or [card.get('image_url')]) if url][:2]
    language = card.get('language')
    orientation = card.get('orientation')
    return (len(images) >= 2 or language in ('英文', 'en')
            or (orientation == 'landscape'
                and language in ('中文', 'zh', '双语', 'both')))


CARD_IMAGE_HOSTS = frozenset({'cmsassets.rgpub.io', 'cdn.playloltcg.com'})
CARD_IMAGE_LIMIT = 5 * 1024 * 1024
CARD_CACHE_LIMIT = 100
CARD_CACHE_TTL = 90 * 24 * 60 * 60
_CARD_IMAGE_MEM_CACHE = OrderedDict()
_CARD_IMAGE_MEM_CACHE_LOCK = __import__('threading').Lock()
_CARD_IMAGE_MEM_CACHE_MAX = 48


def load_card_image(url, rotate, strict=False):
    """Download a known card CDN image and normalize it off the event loop."""
    import io
    import urllib.request
    from PIL import Image

    cache_key = (url, bool(rotate))
    if not strict:
        with _CARD_IMAGE_MEM_CACHE_LOCK:
            cached = _CARD_IMAGE_MEM_CACHE.get(cache_key)
            if cached is not None:
                _CARD_IMAGE_MEM_CACHE.move_to_end(cache_key)
                return cached

    stage = 'download'
    try:
        parsed = urlsplit(url)
        if (not valid_https_url(url) or (parsed.hostname or '').casefold() not in CARD_IMAGE_HOSTS):
            raise ValueError('卡图 CDN 不受信任')

        class KnownCDNRedirects(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                target = urlsplit(newurl)
                if (target.scheme != 'https' or (target.hostname or '').casefold() not in CARD_IMAGE_HOSTS
                        or target.username or target.password):
                    raise ValueError('卡图重定向目标不受信任')
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = urllib.request.build_opener(KnownCDNRedirects())
        request = urllib.request.Request(url, headers={'User-Agent': 'riftref-qq-official'})
        with opener.open(request, timeout=8) as response:
            final = urlsplit(response.geturl())
            if (final.scheme != 'https' or (final.hostname or '').casefold() not in CARD_IMAGE_HOSTS
                    or final.username or final.password):
                raise ValueError('卡图重定向目标不受信任')
            if strict and response.headers.get_content_type().lower() not in ('image/png', 'image/jpeg', 'image/gif', 'image/webp'):
                raise ValueError('卡图 Content-Type 不受支持')
            download_limit = CARD_IMAGE_LIMIT if strict else 10 * 1024 * 1024
            deadline = time.monotonic() + 8
            chunks = []
            total = 0
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError('卡图下载超时')
                chunk = response.read(min(64 * 1024, download_limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > download_limit:
                    break
            data = b''.join(chunks)
        if not data or len(data) > download_limit:
            raise ValueError('卡图超出下载大小限制')

        stage = 'rotate'
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.format not in ('PNG', 'JPEG', 'GIF', 'WEBP'):
                raise ValueError('卡图格式不受支持')
            if rotate and image.height > image.width:
                image = image.rotate(90, expand=True)
            # Resize high-res CDN cards (QQ renders at ~315x440) and encode as JPEG
            # so card images shrink from 1-4MB PNGs to ~60-120KB and load instantly.
            if max(image.width, image.height) > 960:
                image.thumbnail((960, 960), Image.Resampling.LANCZOS)
            if image.mode in ('RGBA', 'LA'):
                bg = Image.new('RGB', image.size, (18, 18, 18))
                bg.paste(image, mask=image.split()[-1])
                image = bg
            elif image.mode != 'RGB':
                image = image.convert('RGB')
            output = io.BytesIO()
            image.save(output, format='JPEG', quality=82, optimize=True, progressive=True)
            result = output.getvalue()
        if len(result) > CARD_IMAGE_LIMIT:
            raise ValueError('处理后的卡图超过 5 MB')
        if not strict:
            with _CARD_IMAGE_MEM_CACHE_LOCK:
                _CARD_IMAGE_MEM_CACHE[cache_key] = result
                _CARD_IMAGE_MEM_CACHE.move_to_end(cache_key)
                while len(_CARD_IMAGE_MEM_CACHE) > _CARD_IMAGE_MEM_CACHE_MAX:
                    _CARD_IMAGE_MEM_CACHE.popitem(last=False)
        return result
    except CardMaterialError:
        raise
    except Exception as error:
        raise CardMaterialError(stage, error) from None


def card_payload(card, mode, msgid, seq):
    title=sanitize_outbound(card.get('title',''))
    code=sanitize_outbound(card.get('code',''))
    heading=card_heading({'title':title,'code':code})
    text=sanitize_outbound(card.get('text',''))
    source=card.get('source_url','')
    image=card.get('image_url','')
    media_reference = isinstance(image, str) and re.fullmatch(r'qqbot-media://image/v1/[A-Za-z0-9._~-]+', image)
    if not valid_https_url(source) or not (valid_https_url(image) or media_reference):
        raise ValueError('卡牌来源或图片 URL 无效')
    if mode=='tuwen':
        if not valid_https_url(image):
            raise ValueError('图文卡片须使用 HTTPS 图片 URL')
        return {'msg_type':8, 'card':{'type':'tuwen','content':{
            'title':heading[:50] or '卡牌', 'description':text[:200] or '卡牌资料',
            'url':source, 'pic_url':image}}, 'msg_id':msgid, 'msg_seq':seq}
    images=card.get('image_urls') or [image]
    if not all(valid_https_url(url) or (isinstance(url, str) and re.fullmatch(r'qqbot-media://image/v1/[A-Za-z0-9._~-]+', url)) for url in images):
        raise ValueError('卡牌图片 URL 无效')
    orientations = card.get('image_orientations') or []
    image_markup = []
    for index, url in enumerate(images):
        orientation = orientations[index] if index < len(orientations) else card.get(
            'image_orientation', card.get('orientation'))
        dimensions = '#440px #315px' if orientation == 'landscape' else '#315px #440px'
        image_markup.append('\n\n![' + escape_markdown(title) + ' ' + dimensions + '](' + url + ')')
    content=(escape_markdown(heading)+'\n\n'+escape_markdown(text).replace('\n','  \n')+
             '\n\n[来源]('+source+')'+''.join(image_markup))
    return {'msg_type':2,'markdown':{'content':content,'force_verify_image_resource':True},
            'msg_id':msgid,'msg_seq':seq}


CREDENTIAL_KEYS = frozenset(('QQ_APP_ID', 'QQ_CLIENT_SECRET'))
MODEL_KEYS = frozenset(('LLM_BASE_URL', 'LLM_API_KEY', 'LLM_MODEL',
                       'LLM_FALLBACK_MODEL', 'LLM_FALLBACK_MODELS',
                       'LLM_REASONING_EFFORT', 'LLM_REASONING_EFFORT_POLICIES',
                       'LLM_MODEL_EFFORTS'))


def resolve_fallback_config(config):
    """Prefer the plural fallback key even when it is explicitly empty."""
    if 'LLM_FALLBACK_MODELS' in config:
        return config.get('LLM_FALLBACK_MODELS') or ''
    return config.get('LLM_FALLBACK_MODEL', '') or ''


def load_credentials(environ=None):
    """Parse only approved assignments, never execute shell or expand variables."""
    env = os.environ if environ is None else environ
    path = Path(env.get('RIFTREF_CREDENTIALS_FILE', '~/.config/riftref-qq-official/credentials.env')).expanduser()
    values = {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if 'RIFTREF_CREDENTIALS_FILE' in env:
            raise ValueError('指定的凭据文件不存在') from None
    except OSError:
        raise ValueError('无法安全打开凭据文件') from None
    else:
        try:
            metadata = os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o177 or metadata.st_size > 65536):
                raise ValueError('凭据文件须属当前用户、权限不宽于 0600 且不超过 64 KiB')
            with os.fdopen(fd, encoding='utf-8') as stream:
                fd = None
                for line in stream:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    if line.startswith('export '):
                        line = line[7:].lstrip()
                    key, sep, raw = line.partition('=')
                    if not sep or key.strip() not in CREDENTIAL_KEYS:
                        raise ValueError('凭据文件含不允许的字段或格式')
                    tokens = shlex.split(raw, comments=True, posix=True)
                    if len(tokens) > 1:
                        raise ValueError('凭据文件值须为单个字符串')
                    values[key.strip()] = tokens[0] if tokens else ''
        except (UnicodeError, ValueError):
            raise ValueError('凭据文件格式或权限无效；仅允许指定字段') from None
        finally:
            if fd is not None:
                os.close(fd)
    # Explicit environment values override file values, including empty values.
    values.update({key: env[key] for key in CREDENTIAL_KEYS if key in env})
    return values


def load_model_config(environ=None):
    """Load model settings from a separately protected file and environment."""
    env=os.environ if environ is None else environ
    path=Path(env.get('RIFTREF_MODEL_FILE','~/.config/riftref-qq-official/model.env')).expanduser()
    values={}
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    except FileNotFoundError:
        if 'RIFTREF_MODEL_FILE' in env: raise ValueError('指定的模型配置文件不存在') from None
    except OSError:
        raise ValueError('无法安全打开模型配置文件') from None
    else:
        try:
            metadata=os.fstat(fd)
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid!=os.getuid()
                    or metadata.st_mode&0o177 or metadata.st_size>65536):
                raise ValueError('模型配置文件权限或所有者无效')
            with os.fdopen(fd,encoding='utf-8') as stream:
                fd=None
                for line in stream:
                    line=line.strip()
                    if not line or line.startswith('#'): continue
                    if line.startswith('export '): line=line[7:].lstrip()
                    key,sep,raw=line.partition('=')
                    if not sep or key.strip() not in MODEL_KEYS: raise ValueError('模型配置文件含不允许的字段或格式')
                    field=key.strip()
                    tokens=shlex.split(raw,comments=True,posix=True)
                    if len(tokens)>1 and field not in ('LLM_FALLBACK_MODELS','LLM_MODEL_EFFORTS'):
                        raise ValueError('模型配置值须为单个字符串')
                    values[field]=(' '.join(tokens) if field in ('LLM_FALLBACK_MODELS','LLM_MODEL_EFFORTS')
                                   else tokens[0] if tokens else '')
        except (UnicodeError,ValueError):
            raise ValueError('模型配置文件格式或权限无效') from None
        finally:
            if fd is not None: os.close(fd)
    values.update({key:env[key] for key in MODEL_KEYS if key in env})
    base=values.get('LLM_BASE_URL','').strip()
    key=values.get('LLM_API_KEY','').strip()
    parsed=urlsplit(base) if base else None
    host=(parsed.hostname or '').casefold() if parsed else ''
    try: ip_loopback=ipaddress.ip_address(host).is_loopback
    except ValueError: ip_loopback=False
    loopback=bool(parsed and parsed.scheme=='http' and (host=='localhost' or ip_loopback)
                  and not parsed.username and not parsed.password)
    if base and not loopback and (not parsed or parsed.scheme!='https' or not key):
        raise ValueError('非回环模型服务须使用 HTTPS 并配置 API key')
    if key and parsed and parsed.scheme=='http' and not loopback:
        raise ValueError('API key 只能通过 HTTPS 或回环地址发送')
    return values


def normalize_reasoning_config(model_config, *, warn=True):
    """Validate effort settings without logging or preserving raw invalid values."""
    invalid_efforts = configure_model_efforts(model_config.get('LLM_MODEL_EFFORTS'))
    if warn and invalid_efforts:
        LOG.warning('部分模型推理等级支持配置无效，已忽略')
    raw_effort = model_config.get('LLM_REASONING_EFFORT')
    effort = normalize_reasoning_effort(raw_effort)
    if warn and 'LLM_REASONING_EFFORT' in model_config and effort is None:
        LOG.warning('推理等级配置无效或未支持，已忽略')
    raw_policies = model_config.get('LLM_REASONING_EFFORT_POLICIES')
    policies, invalid_policies = normalize_reasoning_policies(raw_policies)
    if warn and invalid_policies:
        LOG.warning('部分推理等级策略无效或未支持，已忽略')
    return effort, policies


SEMANTIC_ANSWER_RESERVE_SECONDS = 175
SEMANTIC_RETRY_MIN_REMAINING_SECONDS = 15
SEMANTIC_RETRYABLE_REASONS = frozenset({'http_error', 'connection', 'service', 'rate_limit'})


def semantic_timeout_budget(remaining_layers, remaining, layer_timeout=None):
    """Bound semantic recognition by the layers left and the answer reserve."""
    if layer_timeout is None:
        layer_timeout = semantic_layer_timeout()
    return max(0.0, min(layer_timeout * max(0, remaining_layers),
                        remaining - SEMANTIC_ANSWER_RESERVE_SECONDS))


def settle_confirmed_cards(mentions, followup):
    """Resolve names the user already confirmed in the question being followed up."""
    codes = {code.casefold() for item in followup
             for code in re.findall(r'已确认卡牌：[^\n]*（([^（）\n]+)）', item['question'])}
    settled = []
    for mention in mentions:
        matches = [card for card in (mention.get('candidates') or [])
                   if str(card.get('code', '')).casefold() in codes]
        if mention.get('status') in ('ambiguous', 'unknown') and len(matches) == 1:
            mention = {**mention, 'status': 'resolved', 'candidates': matches, 'interpretation': ''}
        settled.append(mention)
    return settled


class Bot:
    def __init__(self, appid, secret, entries, *, credentials=None, state_file=None, api=None, card_reply_mode=None):
        self.card_reply_mode = (card_reply_mode if card_reply_mode is not None else os.getenv('CARD_REPLY_MODE','markdown')).strip().lower()
        if self.card_reply_mode not in ('markdown','tuwen','split'):
            raise ValueError('CARD_REPLY_MODE 须为 markdown、tuwen 或 split')
        self.card_button_mode = os.getenv('CARD_BUTTON_MODE', 'command').strip().lower()
        if self.card_button_mode not in ('command', 'callback'):
            raise ValueError('CARD_BUTTON_MODE 须为 command 或 callback')
        self.card_unavailable_until = {}
        self.card_material_unavailable_until = {}
        self.card_media_cache = OrderedDict()
        self.richmedia_cache = OrderedDict()
        self.keyboard_unavailable_until = {}
        self.recall_unavailable_until = {}
        self.paging_inflight = set()
        self.interaction_seen = OrderedDict()
        self.interaction_clicks = OrderedDict()
        self.intents = (1 << 25) | (1 << 26)
        self.appid, self.secret, self.entries = appid, secret, entries
        self.token, self.expires = None, 0
        self.session = None
        self.seq, self.session_id = None, None
        self.seen = OrderedDict()
        self.tasks = set()
        self.token_lock = asyncio.Lock()
        self.credentials = credentials if credentials is not None else os.environ
        self.state_file = Path(state_file) if state_file else None
        self.api = api or API
        self.state = {'connected': False, 'last_event_at': None, 'last_send_at': None}
        self.sent_parts = OrderedDict()
        self.card_attempted = OrderedDict()
        self.pending = {}
        self.card_history = {}
        from riftref_core.bug_report import RecentContextBuffer
        self.recent_context = RecentContextBuffer()
        self.bug_report_log = os.environ.get('BUG_REPORT_LOG', str(Path(__file__).resolve().parent / 'logs' / 'bug-reports.jsonl'))
        self.model_gate = asyncio.Semaphore(2)
        # Set in production so both bots share one judge; unset runs the in-process judge.
        self.shared_judge_url = os.environ.get('SHARED_JUDGE_URL', '').strip()
        self.interactions = InteractionLog()
        self.semantic_recognition_stats = []
        self.interactions.redaction_secrets = [self.credentials.get(k,'') for k in
                                               ('QQ_APP_ID','QQ_CLIENT_SECRET','LLM_API_KEY')
                                               if isinstance(self.credentials.get(k),str) and len(self.credentials.get(k,''))>=8]
        self.image_unverified_logged = False
        self.notify_warning_logged = False
        self._last_status_write = 0.0

    def status(self, **changes):
        prev_connected = self.state.get('connected')
        self.state.update(changes)
        if self.state_file is None:
            return
        now = time.monotonic()
        connected_changed = self.state.get('connected') != prev_connected
        error_changed = not {'last_error', 'last_error_code'}.isdisjoint(changes)
        if not (connected_changed or error_changed) and (now - self._last_status_write) < 5.0:
            return
        self._last_status_write = now
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix='.qq-status-', dir=self.state_file.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump({**self.state, 'updated_at': datetime.now(timezone.utc).isoformat()}, stream)
            os.replace(name, self.state_file)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def safe_message(self, message):
        if not isinstance(message, str):
            return ''
        secrets = [self.appid, self.secret, self.token, self.credentials.get('LLM_API_KEY')]
        for value in sorted((value for value in secrets if value), key=len, reverse=True):
            for variant in (value, quote(value, safe=''), json.dumps(value)[1:-1]):
                message = message.replace(variant, '[redacted]')
        message = re.sub(r'(?i)(authorization|qqbot|bearer|clientsecret|access_token|api_key|presigned_url|token|signature)\b[^\n]*', '[redacted]', message)
        message = re.sub(r'https?://\S+', '[url]', message)
        message = re.sub(r'[\r\n\x00-\x1f\x7f]', ' ', message)
        return message[:240]

    def log_card_pipeline_error(self, stage, error):
        if isinstance(error, CardMaterialError):
            stage = error.stage
            exception_type = error.exception_type
            status, code = error.status, error.code
            message = self.safe_message(error.message) or '(无错误消息)'
            frames = error.frames
        else:
            exception_type = type(error).__name__
            status = getattr(error, 'status', None)
            code = getattr(error, 'code', None)
            raw_message = getattr(error, 'message', None) or str(error)
            message = self.safe_message(raw_message) or '(无错误消息)'
            frames = ()
            tb = error.__traceback__
            locations = []
            while tb:
                locations.append((tb.tb_frame.f_code.co_filename, tb.tb_lineno,
                                  tb.tb_frame.f_code.co_name))
                tb = tb.tb_next
            frames = tuple(locations)
        LOG.warning('卡牌发送阶段失败 stage=%s status=%s code=%s exception=%s message=%s stack=%s',
                    stage, status, code, exception_type, message, frames)

    async def response_data(self, resp, context='response'):
        content_type = str(resp.headers.get('Content-Type', '')).split(';', 1)[0].strip().lower()
        if not re.fullmatch(r'[a-z0-9.+-]+/[a-z0-9.+-]+', content_type):
            content_type = '(unknown)'
        data = None
        if context == 'PUT /interactions/{interaction_id}' and 200 <= resp.status < 300:
            raw = await resp.read()
            LOG.debug('QQ 互动响应 status=%s Content-Type=%s body_bytes=%s empty=%s',
                      resp.status, self.safe_message(content_type)[:100], len(raw), not raw.strip())
            if resp.status == 204 or not raw.strip():
                return {}
            if content_type in ('application/json', 'text/plain'):
                try:
                    if json.loads(raw) == {}:
                        return {}
                except (ValueError, UnicodeDecodeError):
                    pass
            raise RuntimeError('PUT /interactions/{interaction_id} 响应内容无效')
        try:
            data = await resp.json()
        except (ValueError, aiohttp.ContentTypeError):
            data = None
        business_code = data.get('code') if isinstance(data, dict) else None
        if isinstance(business_code, str) and re.fullmatch(r'-?\d+', business_code):
            business_code = int(business_code)
        if not 200 <= resp.status < 300 or (isinstance(business_code, int) and business_code != 0):
            try:
                retry_after = float(resp.headers.get('Retry-After', '0'))
            except (ValueError, OverflowError):
                retry_after = 0
            code = business_code
            response_message = self.safe_message(data.get('message', '')) if isinstance(data, dict) else ''
            error = QQError(resp.status, code, retry_after, 'QQ 接口返回错误')
            error.response_message = response_message
            self.status(last_error='QQError', last_error_code=error.code if error.code is not None else resp.status)
            LOG.warning('QQ HTTP %s code=%s message=%s', error.status, error.code, error.message)
            raise error
        if isinstance(data, dict):
            return data
        raise RuntimeError(f'{context} 响应不是有效 JSON 对象')

    async def access_token(self, force=False):
        if not force and self.token and time.monotonic() < self.expires:
            return self.token
        async with self.token_lock:
            if not force and self.token and time.monotonic() < self.expires:
                return self.token
            async with self.session.post(AUTH_API + '/app/getAppAccessToken', json={'appId': self.appid, 'clientSecret': self.secret}, allow_redirects=False) as resp:
                data = await self.response_data(resp, context='POST /app/getAppAccessToken')
            if not isinstance(data.get('access_token'), str) or not data['access_token']:
                raise RuntimeError('QQ getAppAccessToken 响应缺少有效 access_token')
            expires_in = data.get('expires_in')
            if isinstance(expires_in, str) and expires_in.isdigit():
                expires_in = int(expires_in)
            if not isinstance(expires_in, int) or isinstance(expires_in, bool) or expires_in <= 0:
                raise RuntimeError('QQ getAppAccessToken 响应缺少有效 expires_in')
            self.token = data['access_token']
            self.expires = time.monotonic() + max(1, expires_in - 120)
            return self.token

    async def request(self, method, path, *, retry_errors=True, **kwargs):
        for attempt in range(4):
            token = await self.access_token()
            try:
                async with self.session.request(method, self.api + path, headers={'Authorization': 'QQBot ' + token}, allow_redirects=False, **kwargs) as resp:
                    if resp.status == 401 and attempt == 0 and retry_errors:
                        self.token, self.expires = None, 0
                        continue
                    if method.upper() == 'PUT' and re.fullmatch(r'/interactions/[^/]+', path):
                        context = 'PUT /interactions/{interaction_id}'
                    elif re.fullmatch(r'/v2/(groups|users)/[^/]+/(messages|files)', path):
                        context = re.sub(r'(/v2/(?:groups|users)/)[^/]+/', r'\1{openid}/', method.upper() + ' ' + path)
                    elif path.split('?', 1)[0] in ('/gateway', '/v2/media-images', '/v2/media-images/prepare', '/v2/media-images/complete'):
                        context = method.upper() + ' ' + path.split('?', 1)[0]
                    else:
                        context = method.upper() + ' /[endpoint]'
                    return await self.response_data(resp, context=context)
            except QQError as error:
                if not retry_errors or attempt == 3 or (error.status != 429 and error.status < 500):
                    raise
                await asyncio.sleep(backoff(attempt, error.retry_after))

    async def send(self, path, payload):
        if payload.get('msg_type') in (2,7,8):
            data = await self.request('POST', path, json=payload, retry_errors=False)
        else:
            data = await self.request('POST', path, json=payload)
        self.status(last_send_at=datetime.now(timezone.utc).isoformat())
        return data if isinstance(data, dict) else None

    async def recall_message(self, scene, target, message_id):
        """Recall one bot message; failures only degrade to leaving it in place."""
        if (not isinstance(target, str) or not target
                or not isinstance(message_id, str) or not message_id):
            return False
        if self.recall_unavailable_until.get(scene, 0) > time.monotonic():
            return False
        kind = 'groups' if scene == 'group' else 'users'
        path = (f'/v2/{kind}/{quote(target, safe="")}/messages/'
                + quote(message_id, safe=''))
        try:
            await self.request('DELETE', path, retry_errors=False)
        except Exception as error:
            status, code = getattr(error, 'status', None), getattr(error, 'code', None)
            LOG.warning('stage=candidate-recall success=false status=%s code=%s', status, code)
            if (code == 40062003
                    or (scene != 'group' and isinstance(code, int)
                        and 40060000 <= code < 40070000)):
                self.recall_unavailable_until[scene] = time.monotonic() + 3600
            return False
        return True

    async def ask_shared_judge(self, question, context, timeout, failure):
        """Rule through the judge service that also serves the OneBot bot."""
        async with self.session.post(self.shared_judge_url,
                                     json={'question': question, 'context': context,
                                           'timeout': timeout - 5},
                                     timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            if response.status == 504:
                raise asyncio.TimeoutError
            if response.status != 200:
                raise RuntimeError(f'shared judge HTTP {response.status}')
            payload = await response.json()
        failure.update(payload.get('failure') or {})
        if payload.get('type') == 'CitationAnswer' and 'body' in payload:
            return CitationAnswer(payload['body'], tuple(payload.get('references') or ()),
                                  ruling=payload.get('ruling', True))
        return str(payload['text'])

    async def finish_candidate_page(self, pending, scene, target, page, message_id):
        """Record the new page, then recall the previous one while it is still eligible."""
        if not isinstance(pending, dict):
            return
        old_id = pending.get('message_id')
        old_sent_at = pending.get('sent_at')
        now = time.monotonic()
        pending['page'] = page
        pending['message_id'] = (message_id
                                 if isinstance(message_id, str) and message_id else None)
        pending['sent_at'] = now
        if (isinstance(old_id, str) and old_id
                and isinstance(old_sent_at, (int, float))
                and now - old_sent_at < 110):
            await self.recall_message(scene, target, old_id)

    def record_card_attempt(self, key, seq):
        self.card_attempted[key]=max(seq,self.card_attempted.get(key,0))
        if len(self.card_attempted)>5000:
            self.card_attempted.popitem(last=False)

    def send_log_event(self, key, seq, status, image, user_openid=None):
        typ,target,msgid=key
        group=typ.startswith('GROUP')
        return {'event':'send','timestamp':datetime.now(timezone.utc).isoformat(),
                'message_id':msgid,'interaction_id':msgid,'chat_type':'group' if group else 'private',
                'group_openid':target if group else None,'user_openid':user_openid or (target if not group else None),
                'msg_seq':seq,'status':status,'image':image}

    async def send_reply(self, path, result, msgid, key, user_openid=None, seq_offset=0, reserve=0, track_attempts=False):
        clean_result = sanitize_outbound(result)
        chunks = split_text(clean_result)
        capacity=max(0,reply_limit(key)-seq_offset-reserve)
        if capacity==0:
            return 0, None
        sent_count, sent_id = 0, None

        def note_sent(data):
            nonlocal sent_count, sent_id
            sent_count += 1
            if isinstance(data, dict) and isinstance(data.get('id'), str) and data['id']:
                sent_id = data['id']
        if clean_result.endswith(SEMANTIC_UNCERTAINTY_NOTICE):
            main_chunks = split_text(clean_result[:-len(SEMANTIC_UNCERTAINTY_NOTICE)].rstrip())
            suffix_chunks = split_text(SEMANTIC_UNCERTAINTY_NOTICE)
            if len(main_chunks) + len(suffix_chunks) > capacity:
                main_capacity = max(0, capacity - len(suffix_chunks))
                main_chunks = main_chunks[:main_capacity]
                if main_chunks:
                    main_chunks[-1] = truncate_reply_chunk(main_chunks[-1])
                chunks = main_chunks + suffix_chunks
        if len(chunks)>capacity:
            chunks=chunks[:capacity]
            chunks[-1]=truncate_reply_chunk(chunks[-1])
        completed = self.sent_parts.setdefault(key, set())
        for part_index, chunk in enumerate(chunks, 1):
            index=seq_offset+part_index
            if index+reserve>reply_limit(key):
                break
            if index in completed:
                continue
            if track_attempts and index+reserve==reply_limit(key) and part_index<len(chunks):
                chunk=truncate_reply_chunk(chunk)
            if track_attempts:
                self.record_card_attempt(key,index)
            payload = {'msg_type': 0, 'content': chunk, **reply_reference(key, msgid), 'msg_seq': index}
            try:
                note_sent(await self.send(path, payload))
                await asyncio.to_thread(self.interactions.append, self.send_log_event(key,index,'sent',False,user_openid))
            except QQError as error:
                self.status(last_error='QQError',last_error_code=error.code if error.code is not None else error.status)
                # Retry without URLs only for the platform's dedicated URL rejection.
                if without_urls(chunk) == chunk or error.code != 304023:
                    await asyncio.to_thread(self.interactions.append, self.send_log_event(key,index,'failed',False,user_openid))
                    raise
                LOG.warning('QQ 链接降级 code=%s message=%s', error.code, error.message)
                if track_attempts:
                    index+=1
                    seq_offset+=1
                    if index+reserve>reply_limit(key):
                        raise
                    self.record_card_attempt(key,index)
                    payload={**payload,'msg_seq':index}
                    if index+reserve==reply_limit(key) and part_index<len(chunks):
                        chunk=truncate_reply_chunk(chunk)
                try:
                    note_sent(await self.send(path, {**payload, 'content': without_urls(chunk)}))
                except Exception as fallback_error:
                    await asyncio.to_thread(self.interactions.append, self.send_log_event(key,index,'unconfirmed' if isinstance(fallback_error, asyncio.TimeoutError) else 'failed',False,user_openid))
                    raise
                await asyncio.to_thread(self.interactions.append, self.send_log_event(key,index,'sent',False,user_openid))
            except Exception as send_error:
                if not isinstance(send_error, QQError):
                    await asyncio.to_thread(self.interactions.append, self.send_log_event(key,index,'unconfirmed' if isinstance(send_error, asyncio.TimeoutError) else 'failed',False,user_openid))
                raise
            completed.add(index)
        if len(self.sent_parts) > 5000:
            self.sent_parts.popitem(last=False)
        return sent_count, (sent_id if sent_count == 1 else None)

    async def send_citation_answer(self, path, answer, msgid, key, user_openid=None, seq_offset=0):
        """Render structured evidence citations as safe Markdown, with complete text fallback."""
        from riftref_core.format_utils import format_ruling_answer, renumber_citations
        raw_body = clean_model_markdown(answer.body)
        raw_refs = [ref for ref in answer.references if isinstance(ref, dict)]
        citation_pattern = re.compile(r'(?<!!)\[(\d+(?:\s*(?:,|-)\s*\d+)*)\]')
        usable_refs = [ref for ref in raw_refs
                       if isinstance(ref.get('n'), int) and ref['n'] > 0 and valid_source_url(ref.get('url'))]
        valid_numbers = {ref['n'] for ref in usable_refs}
        unavailable = False

        def normalize_citation(match):
            nonlocal unavailable
            numbers = []
            for part in re.split(r'\s*,\s*', match.group(1)):
                bounds = re.fullmatch(r'(\d+)\s*-\s*(\d+)', part)
                if bounds:
                    start, end = map(int, bounds.groups())
                    selected = sorted(n for n in valid_numbers if start <= n <= end)
                    if end < start or len(selected) != end - start + 1:
                        unavailable = True
                else:
                    number = int(part)
                    selected = [number] if number in valid_numbers else []
                    if not selected:
                        unavailable = True
                numbers.extend(selected)
            numbers = list(dict.fromkeys(numbers))
            return ''.join(f'[{number}]' for number in numbers)

        # Unusable numbers go first: left in place they would collide with renumbered ones.
        body = citation_pattern.sub(normalize_citation, raw_body)
        if unavailable:
            body = re.sub(r'([、，,])(?:\s*[、，,])+', r'\1', body)
        body, ordered_refs = renumber_citations(body, usable_refs)
        if answer.ruling:
            body = format_ruling_answer(body, None, include_sources=False)
        references = {num: {**ref, 'n': num} for num, ref in ordered_refs}
        cited = sorted(references)
        if unavailable:
            body = body.rstrip() + '\n\n（部分引用缺少可用来源链接，相关依据不足。）'

        def short_title(value, limit=180):
            raw = str(value or '资料')
            output, used = [], 0
            for char in raw:
                size = len(char.encode('utf-8'))
                if used + size > limit:
                    return ''.join(output) + '…'
                output.append(char); used += size
            return ''.join(output)

        records = []
        for number in cited:
            ref = references[number]
            records.append((number, short_title(ref.get('title')), ref.get('url')))
        record_by_number = {record[0]: record for record in records}

        def card_titles(numbers):
            names = []
            for number in numbers:
                ref = references.get(number, {})
                title = str(ref.get('title') or '')
                url = str(ref.get('url') or '')
                if '/cards/' in url or 'card=' in url:
                    name = re.sub(r'[（(][^）)]*[）)]', '', title).strip()
                    if name:
                        names.append(name)
            return names

        def source_tier(number, names):
            ref = references.get(number, {})
            title = str(ref.get('title') or '')
            url = str(ref.get('url') or '')
            if '/cards/' in url or 'card=' in url:
                return 0
            if ref.get('related_errata') is True:
                return 0
            if any(name in title for name in names):
                return 0
            if title.startswith('规则') or '/rules/' in url or '/pages/' in url:
                return 1
            return 2

        def rank_sources(numbers, text, names):
            occurrences = {n: len(re.findall(rf'(?<!!)\[{n}\]', text)) for n in numbers}
            first = {n: text.find(f'[{n}]') for n in numbers}
            return sorted(numbers, key=lambda n: (
                source_tier(n, names), -occurrences[n],
                first[n] if first[n] >= 0 else len(text), n))

        def grouped(lines, limit=1550):
            chunks, current = [], ''
            for line in lines:
                candidate = line if not current else current + '\n' + line
                if current and len(candidate.encode('utf-8')) > limit:
                    chunks.append(current); current = line
                else:
                    current = candidate
            if current:
                chunks.append(current)
            return chunks

        def pack_body(value, limit=1450):
            chunks = split_text(value, limit=limit) if value else []
            # Keep citation tokens intact across message boundaries.
            for index in range(len(chunks) - 1):
                partial = re.search(r'\[\d*$', chunks[index])
                if partial and re.match(r'^\d*\]', chunks[index + 1]):
                    chunks[index + 1] = partial.group() + chunks[index + 1]
                    chunks[index] = chunks[index][:partial.start()]
            chunks = [chunk for chunk in chunks if chunk]
            # A short introductory line followed by one long paragraph should
            # share a message when the combined text fits the platform budget.
            if len(chunks) > 1 and len(chunks[0].encode('utf-8')) < 160:
                first, second = chunks[0], chunks[1]
                allowance = limit - len(first.encode('utf-8'))
                prefix = ''
                for char in second:
                    if len((prefix + char).encode('utf-8')) > allowance:
                        break
                    prefix += char
                while prefix and re.search(r'\[\d*$', prefix):
                    prefix = prefix[:-1]
                if prefix:
                    chunks = [first + prefix, second[len(prefix):], *chunks[2:]]
                    chunks = [chunk for chunk in chunks if chunk]
            return chunks

        def fit_body(value, max_chunks, limit=1450, max_bytes=None):
            original = pack_body(value, limit) if value else []
            if max_chunks > 0 and len(original) <= max_chunks:
                return value, original, False
            if max_chunks <= 0:
                return '', [], bool(value)
            marker = '（已截断）'
            # Notes on which cards were assumed must survive truncation.
            notes = re.search(r'(?:\n+(?:注：[^\n]+|（[^\n]*引用[^\n]*）|'
                              + re.escape(SEMANTIC_UNCERTAINTY_NOTICE) + r'))+\s*$', value)
            protected_suffix = '\n\n' + notes.group().strip() if notes else ''
            if len(protected_suffix.encode('utf-8')) > (max_bytes or limit) // 2:
                protected_suffix = ''
            prefix_value = value[:notes.start()] if protected_suffix else value
            chars = list(prefix_value)
            low, high, best = 0, len(chars), None
            while low <= high:
                middle = (low + high) // 2
                prefix = ''.join(chars[:middle]).rstrip()
                prefix = re.sub(r'\[\d*$', '', prefix).rstrip()
                candidate = prefix + marker + protected_suffix
                fits = (len(candidate.encode('utf-8')) <= max_bytes if max_bytes is not None
                        else len(pack_body(candidate, limit)) <= max_chunks)
                if fits:
                    best = candidate
                    low = middle + 1
                else:
                    high = middle - 1
            if best is None:
                return '', [], bool(value)
            return best, pack_body(best, limit), True

        def escape_source_title(value):
            slash = chr(92)
            for char in slash + '[]()*_`':
                value = value.replace(char, slash + char)
            return value.replace('@', '＠')

        def source_line(record, markdown):
            number, title, url = record
            if markdown:
                safe_title = escape_source_title(title)
                return (f'[{number}] {safe_title} [来源]({url})' if url else
                        f'[{number}] {safe_title}（无可用链接）')
            return (f'[{number}] {title} {url}' if url else
                    f'[{number}] {title}（无可用链接）')

        def build_source_block(numbers, all_numbers=None):
            """Return at most one source message, highest-priority rows first."""
            total = len(cited) if all_numbers is None else len(all_numbers)
            hidden = total - len(numbers)
            while True:
                md_lines = [source_line(record_by_number[n], True) for n in numbers]
                text_lines = [source_line(record_by_number[n], False) for n in numbers]
                if hidden:
                    note = f'另有 {hidden} 条引用来源未列出'
                    md_lines.append(note)
                    text_lines.append(note)
                md = grouped(md_lines)
                text = grouped(text_lines)
                if len(md) <= 1:
                    break
                if not numbers:
                    md, text = [], []
                    break
                numbers = numbers[:-1]
                hidden += 1
            if md:
                md[0] = '来源：\n' + md[0]
                text[0] = '来源：\n' + text[0]
            return numbers, md, text, hidden

        capacity = max(0, reply_limit(key) - max(seq_offset, self.card_attempted.get(key, 0),
                                                max(self.sent_parts.get(key, set()), default=0)))
        names = card_titles(cited)
        ranked = rank_sources(cited, body, names)[:5]
        shown, source_md, source_text, hidden = build_source_block(ranked)
        body_capacity = max(0, capacity - len(source_md))
        if body and body_capacity < 1 and source_md:
            # The answer always keeps the first paragraph; sources yield the slot.
            hidden += len(shown)
            shown, source_md, source_text = [], [], []
            body_capacity = capacity
            if hidden:
                body = body.rstrip() + f'\n\n（另有 {hidden} 条引用来源未列出）'
        body, body_chunks, was_truncated = fit_body(body, body_capacity)
        if was_truncated:
            cited = sorted({int(value) for value in re.findall(r'(?<!!)\[(\d+)\]', body)
                            if int(value) in references})
            records = [record_by_number[n] for n in cited if n in record_by_number]
            names = card_titles(cited)
            ranked = rank_sources(cited, body, names)[:5]
            shown, source_md, source_text, hidden = build_source_block(ranked)
            if len(source_md) + len(body_chunks) > capacity:
                hidden += len(shown)
                shown, source_md, source_text = [], [], []

        # Deliver the answer first and the source links last. Sources still
        # occupy one slot and keep the same budget calculation.
        chunks_md = [escape_markdown(chunk) for chunk in body_chunks] + source_md
        chunks_text = body_chunks + source_text
        if not chunks_md:
            chunks_md = [escape_markdown(body or '（无回复内容）')]
            chunks_text = [body or '（无回复内容）']
        base_seq = max(seq_offset, self.card_attempted.get(key, 0),
                       max(self.sent_parts.get(key, set()), default=0))
        if len(chunks_md) > capacity:
            LOG.warning('stage=citation-budget success=false')
            return
        sent = 0
        for index, chunk in enumerate(chunks_md):
            seq = base_seq + index + 1
            self.record_card_attempt(key, seq)
            payload = {'msg_type': 2, 'markdown': {'content': chunk},
                       **reply_reference(key, msgid), 'msg_seq': seq}
            try:
                scene = 'group' if key[0].startswith('GROUP') else 'c2c'
                unavailable = self.card_unavailable_until.get(scene, (0, None))[0] > time.monotonic()
                if self.card_reply_mode not in ('markdown', 'tuwen') or unavailable:
                    raise RuntimeError('Markdown unavailable')
                await self.send(path, payload)
            except Exception as error:
                LOG.info('stage=citation-markdown success=false status=%s code=%s exception=%s',
                         getattr(error, 'status', None), getattr(error, 'code', None), type(error).__name__)
                # The failed Markdown attempt consumes its sequence number. Refit
                # the unsent body against the remaining text budget, reserving all
                # source chunks and one retry slot per URL-bearing source chunk.
                failed_seq = seq
                delivered_body_count = index
                already_sent_body = ''.join(body_chunks[:min(delivered_body_count, len(body_chunks))])
                remaining_body = (''.join(body_chunks[min(delivered_body_count, len(body_chunks)):])
                                  if delivered_body_count < len(body_chunks) else '')
                visible_body = already_sent_body + remaining_body

                # Keep references and source records in lockstep with the body
                # that was delivered or will be delivered after this failure.
                cited_after_fallback = sorted({int(value) for value in
                    re.findall(r'(?<!!)\[(\d+)\]', visible_body) if int(value) in references})
                fallback_numbers = rank_sources(
                    cited_after_fallback, visible_body,
                    card_titles(cited_after_fallback))[:5]
                _, _, fallback_sources, _ = build_source_block(
                    fallback_numbers, cited_after_fallback)
                fallback_slots = max(0, reply_limit(key) - failed_seq)
                retry_slots = sum('https://' in chunk for chunk in fallback_sources)
                body_reserved = 1 if remaining_body else 0
                if fallback_sources and (len(fallback_sources) + retry_slots +
                                         body_reserved > fallback_slots):
                    fallback_sources = []
                    retry_slots = 0
                body_slots = max(body_reserved, fallback_slots - len(fallback_sources) - retry_slots)
                remaining_body, fallback_body_chunks, fallback_truncated = fit_body(
                    remaining_body, body_slots)
                visible_body = already_sent_body + remaining_body
                cited_after_fallback = sorted({int(value) for value in
                    re.findall(r'(?<!!)\[(\d+)\]', visible_body) if int(value) in references})
                fallback_numbers = rank_sources(
                    cited_after_fallback, visible_body,
                    card_titles(cited_after_fallback))[:5]
                _, _, fallback_sources, _ = build_source_block(
                    fallback_numbers, cited_after_fallback)
                retry_slots = sum('https://' in chunk for chunk in fallback_sources)
                if (len(fallback_sources) + len(fallback_body_chunks) + retry_slots >
                        fallback_slots):
                    fallback_sources = []
                    retry_slots = 0

                fallback_chunks = fallback_body_chunks + fallback_sources
                unavailable_numbers = set()
                fallback_seq = failed_seq
                for offset, plain in enumerate(fallback_chunks):
                    is_source_chunk = offset >= len(fallback_body_chunks)
                    if not is_source_chunk and unavailable_numbers:
                        plain = re.sub(r'(?<!!)\[(\d+)\]',
                                       lambda match: '' if int(match.group(1)) in unavailable_numbers
                                       else match.group(0), plain)
                        plain += '\n（引用来源链接无法发送，相关依据不足。）'
                    fallback_seq += 1
                    if fallback_seq > reply_limit(key):
                        LOG.warning('stage=citation-text-budget success=false')
                        return
                    self.record_card_attempt(key, fallback_seq)
                    plain = sanitize_outbound(plain)
                    try:
                        await self.send(path, {'msg_type': 0, 'content': plain,
                                               **reply_reference(key, msgid), 'msg_seq': fallback_seq})
                    except Exception as text_error:
                        if 'https://' not in plain:
                            LOG.info('stage=citation-text success=false code=%s exception=%s',
                                     getattr(text_error, 'code', None), type(text_error).__name__)
                            return
                        fallback_seq += 1
                        if fallback_seq > reply_limit(key):
                            LOG.warning('stage=citation-text-no-link-budget success=false')
                            return
                        if is_source_chunk:
                            # The body was already delivered. Drop the rows
                            # whose links were rejected, retry once, and note
                            # the affected citation numbers in the same message.
                            rejected = [int(value) for value in
                                        re.findall(r'(?m)^\[(\d+)\]', plain)]
                            kept = [line for line in plain.split('\n')
                                    if 'https://' not in line]
                            kept_text = '\n'.join(kept).strip()
                            if kept_text == '来源：':
                                kept_text = ''
                            note = ('（引用 ' + '、'.join(f'[{n}]' for n in rejected) +
                                    ' 的链接无法发送）') if rejected else '（链接无法发送）'
                            no_link = (kept_text + '\n' + note) if kept_text else note
                        else:
                            unavailable_numbers.update(int(value) for value in
                                                       re.findall(r'(?<!!)\[(\d+)\]', plain))
                            no_link = re.sub(r'(https://[^\s]+)', '（链接无法发送，请在 riftref.org 搜索）', plain)
                            no_link = re.sub(r'(?<!!)\[\d+\]', '', no_link)
                            no_link += '\n（原文对应引用编号已移除，相关依据不足。）'
                        self.record_card_attempt(key, fallback_seq)
                        try:
                            await self.send(path, {'msg_type': 0, 'content': no_link,
                                                   **reply_reference(key, msgid), 'msg_seq': fallback_seq})
                        except Exception as final_error:
                            LOG.info('stage=citation-text-no-link success=false code=%s exception=%s',
                                     getattr(final_error, 'code', None), type(final_error).__name__)
                            return
                    self.sent_parts.setdefault(key, set()).add(fallback_seq)
                    await asyncio.to_thread(self.interactions.append,
                        self.send_log_event(key, fallback_seq, 'sent', False, user_openid))
                return
            self.sent_parts.setdefault(key, set()).add(seq)
            await asyncio.to_thread(self.interactions.append,
                self.send_log_event(key, seq, 'sent', False, user_openid))
            sent += 1

    async def send_candidates(self, path, result, results, msgid, key, user_openid=None,
                              seq_offset=0, allow_zero=False, page=1, pending=None):
        scene = 'group' if key[0].startswith('GROUP') else 'c2c'
        seq = max(seq_offset, self.card_attempted.get(key, 0), max(self.sent_parts.get(key, set()), default=0))
        if seq >= reply_limit(key):
            return
        raw_result = result
        if pending is not None:
            pending.setdefault('nonce', secrets.token_hex(4))
            pending.setdefault('page', 1)
        nonce = pending.get('nonce') if isinstance(pending, dict) else None
        language = pending.get('language', '中文') if isinstance(pending, dict) else '中文'
        page = max(1, min(int(page), candidate_page_count(results)))
        if '回复编号' not in result:
            manual = '群聊请 @机器人并回复编号。' if scene == 'group' else '请回复编号。'
            result = manual + '\n' + result
        if self.keyboard_unavailable_until.get(scene, 0) > time.monotonic() or len(results) > 25:
            sent_count, message_id = await self.send_reply(
                path, result, msgid, key, user_openid, seq_offset=seq, track_attempts=True)
            if sent_count:
                await self.finish_candidate_page(
                    pending, scene, key[1], page,
                    message_id if sent_count == 1 else None)
            return
        seq += 1
        self.record_card_attempt(key, seq)
        prompt = candidate_prompt_prefix(raw_result)
        prompt = prompt.replace('请在两分钟内 @我 并回复编号以继续回答', '请选择对应卡牌（两分钟内有效）')
        prompt = prompt.replace('请在两分钟内回复编号以继续回答', '请选择对应卡牌（两分钟内有效）')
        prompt = prompt.replace('请在两分钟内 @我 并回复编号', '请在两分钟内选择')
        prompt = prompt.replace('请在两分钟内回复编号', '请在两分钟内选择')
        if '两分钟' not in prompt:
            prompt = '候选两分钟内有效。\n' + prompt
        payload = {'msg_type': 2,
                   'markdown': candidate_markdown_payload(results, page, scene, prompt,
                                                          language=language),
                   'keyboard': candidate_keyboard(results, scene, allow_zero=allow_zero,
                                                  page=page, nonce=nonce),
                   **reply_reference(key, msgid), 'msg_seq': seq}
        try:
            data = await self.send(path, payload)
        except Exception as error:
            LOG.warning('stage=candidate-keyboard success=false exception=%s', type(error).__name__)
            if isinstance(error, QQError) and error.code in (40034141, 40034004):
                LOG.warning('stage=candidate-image success=false code=%s', error.code)
                if seq < reply_limit(key):
                    seq += 1
                    self.record_card_attempt(key, seq)
                    retry_payload = {'msg_type': 2,
                                     'markdown': candidate_markdown_payload(
                                         results, page, scene, prompt, thumbnails=False,
                                         language=language),
                                     'keyboard': candidate_keyboard(
                                         results, scene, allow_zero=allow_zero,
                                         page=page, nonce=nonce),
                                     **reply_reference(key, msgid), 'msg_seq': seq}
                    try:
                        retry_data = await self.send(path, retry_payload)
                    except Exception as retry_error:
                        LOG.warning('stage=candidate-image-retry success=false exception=%s',
                                    type(retry_error).__name__)
                    else:
                        self.sent_parts.setdefault(key, set()).add(seq)
                        await asyncio.to_thread(self.interactions.append,
                            self.send_log_event(key, seq, 'sent', False, user_openid))
                        await self.finish_candidate_page(
                            pending, scene, key[1], page,
                            retry_data.get('id') if isinstance(retry_data, dict) else None)
                        return
                sent_count, message_id = await self.send_reply(
                    path, candidate_page_text(results, page, scene, allow_zero),
                    msgid, key, user_openid, seq_offset=seq, track_attempts=True)
                if sent_count:
                    await self.finish_candidate_page(
                        pending, scene, key[1], page,
                        message_id if sent_count == 1 else None)
                return
            if seq < reply_limit(key):
                sent_count, message_id = await self.send_reply(
                    path, result, msgid, key, user_openid,
                    seq_offset=seq, track_attempts=True)
                if sent_count:
                    await self.finish_candidate_page(
                        pending, scene, key[1], page,
                        message_id if sent_count == 1 else None)
        else:
            self.sent_parts.setdefault(key, set()).add(seq)
            await asyncio.to_thread(self.interactions.append, self.send_log_event(key, seq, 'sent', False, user_openid))
            await self.finish_candidate_page(
                pending, scene, key[1], page,
                data.get('id') if isinstance(data, dict) else None)

    async def send_help_menu(self, path, msgid, key, user_openid=None, seq_offset=0):
        scene = 'group' if key[0].startswith('GROUP') else 'c2c'
        seq = max(seq_offset, self.card_attempted.get(key, 0), max(self.sent_parts.get(key, set()), default=0))
        if seq >= reply_limit(key):
            return
        payload = {'msg_type': 2, 'markdown': {'content': HELP_TEXT},
                   **reply_reference(key, msgid), 'msg_seq': seq + 1}
        if self.keyboard_unavailable_until.get(scene, 0) <= time.monotonic():
            payload['keyboard'] = help_keyboard(scene)
            payload['markdown'] = {'content': HELP_BUTTON_TEXT + ('\n群聊点按钮后请发送并确认 @机器人。' if scene == 'group' else '')}
        while seq < reply_limit(key):
            seq += 1
            payload = {**payload, 'msg_seq': seq}
            self.record_card_attempt(key, seq)
            try:
                await self.send(path, payload)
            except Exception as error:
                LOG.warning('stage=help-markdown success=false status=%s code=%s exception=%s',
                            getattr(error, 'status', None), getattr(error, 'code', None), type(error).__name__)
                if isinstance(error, QQError) and 'keyboard' in payload and seq < reply_limit(key):
                    payload = {k: v for k, v in payload.items() if k != 'keyboard'}
                    payload['markdown'] = {'content': HELP_TEXT}
                    continue
                break
            else:
                if seq > seq_offset + 1 and 'keyboard' not in payload:
                    self.keyboard_unavailable_until[scene] = time.monotonic() + 300
                self.sent_parts.setdefault(key, set()).add(seq)
                await asyncio.to_thread(self.interactions.append, self.send_log_event(key, seq, 'sent', False, user_openid))
                LOG.info('stage=help-markdown success=true keyboard=%s', 'keyboard' in payload)
                return
        if seq < reply_limit(key):
            LOG.info('stage=help-text fallback=true')
            await self.send_reply(path, HELP_TEXT, msgid, key, user_openid, seq_offset=seq, track_attempts=True)

    async def send_image(self, path, image_url, msgid, key, seq, user_openid=None, image_data=None):
        # file_data Base64 follows the PureChatNext community protocol example; Tencent's snapshot only says binary string.
        if image_data is not None:
            if not isinstance(image_data, bytes) or not image_data or len(image_data) > CARD_IMAGE_LIMIT:
                raise ValueError('split 卡图文件须为不超过 5 MB 的二进制')
            body = {'file_type': 1, 'file_name': 'card-image.png',
                    'file_data': base64.b64encode(image_data).decode('ascii'), 'srv_send_msg': False}
        else:
            body = {'file_type': 1, 'url': image_url, 'srv_send_msg': False}
        data=await self.request('POST',path.rsplit('/messages',1)[0]+'/files',json=body)
        info=data.get('file_info')
        if not isinstance(info,str) or not info: raise RuntimeError('QQ 文件上传未返回 file_info')
        await self.send(path,{'msg_type':7,'media':{'file_info':info},**reply_reference(key,msgid),'msg_seq':seq})
        self.sent_parts.setdefault(key,set()).add(seq)
        await asyncio.to_thread(self.interactions.append, self.send_log_event(key,seq,'sent',True,user_openid))
        LOG.info('QQ 图片消息流程已执行；真实平台效果未验证')

    async def evict_card_media_cache(self, needed=1, protected_keys=()):
        now = time.monotonic()
        protected = set(protected_keys)
        for key, entry in list(self.card_media_cache.items()):
            if entry[0] <= now and key not in protected:
                self.card_media_cache.pop(key, None)
        while len(self.card_media_cache) + needed > CARD_CACHE_LIMIT:
            oldest = next(((key, entry) for key, entry in self.card_media_cache.items() if key not in protected), None)
            if oldest is None:
                break
            oldest_key, oldest_entry = oldest
            old_image_id = oldest_entry[2]
            if old_image_id:
                await self.request('DELETE', '/v2/media-images/' + quote(old_image_id, safe='') + '/delete')
            self.card_media_cache.pop(oldest_key, None)

    @staticmethod
    def is_media_quota_error(error):
        raw = getattr(error, 'response_message', error.message)
        message = raw.casefold() if isinstance(raw, str) else ''
        return any(term in message for term in ('quota', 'limit', '100', '素材', '上限', '额度', '已满'))

    async def delete_oldest_remote_media(self, protected_ids=()):
        protected = set(protected_ids)
        cursor = None
        candidates = []
        for _ in range(10):
            path = '/v2/media-images' + ('?cursor=' + quote(cursor, safe='') if cursor else '')
            page = await self.request('GET', path)
            items = page.get('data', page.get('media_images', page.get('images', page.get('items', []))))
            if isinstance(items, dict):
                items = items.get('items', items.get('media_images', items.get('images', [])))
            if not isinstance(items, list):
                items = []
            for index, item in enumerate(items):
                if not isinstance(item, dict):
                    continue
                image_id = item.get('image_id') or item.get('id')
                if not isinstance(image_id, str) or not image_id or image_id in protected:
                    continue
                expires = item.get('expires_at') or item.get('expire_at') or item.get('expired_at')
                created = item.get('created_at') or item.get('uploaded_at')
                def sortable(value):
                    if not isinstance(value, str): return float('inf')
                    try: return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
                    except (ValueError, OverflowError): return float('inf')
                candidates.append((sortable(expires), sortable(created), index, image_id))
            cursor = page.get('next_cursor') or page.get('cursor')
            if not isinstance(cursor, str) or not cursor:
                break
        if not candidates:
            raise RuntimeError('QQ 素材列表没有可安全淘汰的素材')
        _, _, _, image_id = min(candidates)
        await self.request('DELETE', '/v2/media-images/' + quote(image_id, safe='') + '/delete')
        for cache_key, entry in list(self.card_media_cache.items()):
            if entry[2] == image_id:
                self.card_media_cache.pop(cache_key, None)
        return image_id

    async def prepare_card_media(self, metadata, protected_ids):
        try:
            return await self.request('POST', '/v2/media-images/prepare', json=metadata)
        except QQError as error:
            if not self.is_media_quota_error(error):
                raise
            await self.delete_oldest_remote_media(protected_ids)
            return await self.request('POST', '/v2/media-images/prepare', json=metadata)

    async def materialize_card_images(self, card, force=False, scope=None):
        if not force and not card_needs_media(card):
            return card
        images = [url for url in dict.fromkeys(
            card.get('image_urls') or [card.get('image_url')]) if url][:2]
        if not images:
            return card
        now = time.monotonic()
        cache_owner = (scope, 'transcode' if force else str(card.get('code', ''))) if scope else ('transcode' if force else str(card.get('code', '')))
        card_cache_keys = {(cache_owner, image) for image in images}
        needed = sum(1 for cache_key in card_cache_keys
                     if not (self.card_media_cache.get(cache_key)
                             and self.card_media_cache[cache_key][0] > now))
        await self.evict_card_media_cache(needed, card_cache_keys)
        cooked = []
        protected_ids = {self.card_media_cache[key][2] for key in card_cache_keys
                         if key in self.card_media_cache and self.card_media_cache[key][0] > now}
        for index, url in enumerate(images):
            if not url:
                continue
            cache_key = (cache_owner, url)
            now = time.monotonic()
            entry = self.card_media_cache.get(cache_key)
            if entry and entry[0] > now:
                self.card_media_cache[cache_key] = (now + CARD_CACHE_TTL, entry[1], entry[2])
                self.card_media_cache.move_to_end(cache_key)
                cooked.append(entry[1])
                continue
            rotate_chinese_landscape = (card.get('orientation') == 'landscape'
                and card.get('language') in ('中文', 'zh', '双语', 'both') and index == 0)
            try:
                data = await asyncio.to_thread(load_card_image, url, rotate_chinese_landscape, True) if force else await asyncio.to_thread(load_card_image, url, rotate_chinese_landscape)
            except CardMaterialError:
                raise
            except Exception as error:
                raise CardMaterialError('download', error) from None
            md5 = hashlib.md5(data).hexdigest()
            try:
                prepared = await self.prepare_card_media({
                    'file_name': f"{sanitize_outbound(card.get('code', 'card'))}.png",
                    'file_size': len(data), 'content_type': 'image/png', 'md5': md5,
                    'sha1': hashlib.sha1(data).hexdigest()}, protected_ids)
            except Exception as error:
                raise CardMaterialError('prepare', error) from None
            upload_id, signed_url = prepared.get('upload_id'), prepared.get('presigned_url')
            if (not isinstance(upload_id, str) or not upload_id or not isinstance(signed_url, str)
                    or not valid_media_upload_url(signed_url)):
                raise CardMaterialError('prepare', RuntimeError('QQ 素材预上传响应无效'))
            try:
                async with self.session.put(signed_url, data=data, headers={'Content-Type': 'image/png'}, allow_redirects=False,
                                             timeout=aiohttp.ClientTimeout(total=12)) as response:
                    if not 200 <= response.status < 300:
                        body = await response.content.read(4096)
                        match = re.search(rb'<Code>\s*([A-Za-z0-9_.-]{1,64})\s*</Code>', body)
                        storage_code = match.group(1).decode('ascii') if match else None
                        LOG.warning('stage=put success=false status=%s storage_code=%s', response.status, storage_code)
                        error = QQError(response.status, message='素材 PUT 上传失败')
                        error.storage_code = storage_code
                        raise error
                    LOG.info('stage=put success=true status=%s', response.status)
                    etag = response.headers.get('ETag', '').strip('"')
                if not etag or etag.lower() != md5:
                    raise RuntimeError('QQ 素材 ETag 校验失败')
            except Exception as error:
                raise CardMaterialError('put', error) from None
            try:
                completed = await self.request('POST', '/v2/media-images/complete', json={'upload_id': upload_id, 'md5': etag.lower()})
            except Exception as error:
                raise CardMaterialError('complete', error) from None
            image_id = completed.get('image_id')
            token = completed.get('url')
            if not isinstance(image_id, str) or not image_id or not isinstance(token, str) or not token:
                raise CardMaterialError('complete', RuntimeError('POST /v2/media-images/complete 响应缺少 image_id 或 url'))
            uri = token if token.startswith('qqbot-media://image/v1/') else 'qqbot-media://image/v1/' + token.rsplit('/', 1)[-1]
            if not re.fullmatch(r'qqbot-media://image/v1/[A-Za-z0-9._~-]+', uri):
                raise CardMaterialError('complete', RuntimeError('QQ 素材引用无效'))
            # The preview URL is deliberately not persisted; `url` is the Markdown media URI token.
            self.card_media_cache[cache_key] = (now + CARD_CACHE_TTL, uri, image_id)
            protected_ids.add(image_id)
            cooked.append(uri)
        if cooked:
            return {**card, 'image_url': cooked[0], 'image_urls': cooked}
        return card

    async def upload_rich_card(self, path, key, card, url):
        """Upload image bytes and cache file_info only for the same scene and recipient."""
        scene = 'group' if key[0].startswith('GROUP') else 'c2c'
        cache_key = (scene, key[1], url)
        entry = self.richmedia_cache.get(cache_key)
        now = time.monotonic()
        if entry and entry[0] > now:
            self.richmedia_cache.move_to_end(cache_key)
            return entry[1]
        self.richmedia_cache.pop(cache_key, None)
        rotate = card.get('orientation') == 'landscape' and card.get('language') in ('中文', 'zh', '双语', 'both')
        image_data = await asyncio.to_thread(load_card_image, url, rotate, True)
        body = {'file_type': 1, 'file_name': 'card-image.png',
                'file_data': base64.b64encode(image_data).decode('ascii'), 'srv_send_msg': False}
        response = await self.request('POST', path.rsplit('/messages', 1)[0] + '/files', json=body, retry_errors=False)
        info = response.get('file_info')
        if not isinstance(info, str) or not info:
            raise RuntimeError('QQ 文件上传未返回 file_info')
        ttl = response.get('ttl')
        if isinstance(ttl, int) and not isinstance(ttl, bool) and (ttl == 0 or ttl > 1):
            lifetime = 3600 if ttl == 0 else min(ttl - 1, 3600)
            self.richmedia_cache[cache_key] = (time.monotonic() + lifetime, info)
            while len(self.richmedia_cache) > 100:
                self.richmedia_cache.popitem(last=False)
        return info

    async def retry_card_image_transfer(self, path, card, result, msgid, key, payload, attempted, user_openid, source_card=None):
        """Retry image transfer once, then use image-free text within the reply budget."""
        limit = min(reply_limit(key), 3) if key[0].endswith('_INTERACTION') else reply_limit(key)
        fatal_codes = (40034025, 40034026, 40034027)
        source_card = source_card or card
        fallback_images = list(dict.fromkeys(
            source_card.get('image_urls') or [source_card.get('image_url')]))[:2]
        retry_images = list(dict.fromkeys(
            card.get('image_urls') or [card.get('image_url')]))[:2]
        started = time.monotonic()
        try:
            cooked = []
            for url in retry_images:
                if isinstance(url, str) and url.startswith('qqbot-media://image/v1/'):
                    cooked.append(url)
                    continue
                one = {**card, 'image_url': url, 'image_urls': [url]}
                converted = await self.materialize_card_images(one, force=True, scope=(key[0].split('_')[0], key[1]))
                cooked.append(converted['image_url'])
            if not cooked:
                raise RuntimeError('卡图缺失')
            scene = 'group' if key[0].startswith('GROUP') else 'c2c'
            converted_card = card_with_guidance(
                {**card, 'image_url': cooked[0], 'image_urls': cooked}, scene,
                'keyboard' in payload, self.card_button_mode)
            retry = card_payload(converted_card, 'markdown', msgid, attempted + 1)
            retry.pop('msg_id', None)
            retry.update(reply_reference(key, msgid))
            if 'keyboard' in payload:
                retry['keyboard'] = payload['keyboard']
            LOG.info('stage=material-retry success=true')
        except Exception as error:
            LOG.warning('stage=material-retry success=false material_stage=%s status=%s code=%s storage_code=%s exception=%s elapsed_ms=%d',
                        getattr(error, 'stage', 'unknown'), getattr(error, 'status', None),
                        getattr(error, 'code', None), getattr(error, 'storage_code', None),
                        getattr(error, 'exception_type', type(error).__name__), int((time.monotonic()-started)*1000))
            retry = None
        if retry is not None and attempted < limit:
            attempted += 1
            self.record_card_attempt(key, attempted)
            try:
                await self.send(path, retry)
            except Exception as error:
                LOG.warning('stage=material-send success=false code=%s exception=%s',
                            getattr(error, 'code', None), type(error).__name__)
                if isinstance(error, QQError) and error.code in fatal_codes:
                    return
            else:
                self.sent_parts.setdefault(key, set()).add(attempted)
                await asyncio.to_thread(self.interactions.append, self.send_log_event(key, attempted, 'sent', True, user_openid))
                LOG.info('stage=material-send success=true')
                return
        if attempted >= limit:
            return
        # Reserve one slot for the text notice and spend the rest on card images.
        slots = max(0, limit - attempted - 1)
        planned = min(len(fallback_images), slots)
        labels = list(source_card.get('image_labels') or card.get('image_labels') or [])
        labels = labels[:len(fallback_images)]
        for index in range(len(labels), len(fallback_images)):
            labels.append(('中文', '英文')[index] if index < 2 else f'第{index + 1}张')
        files = []
        failed_labels = []
        for index, url in enumerate(fallback_images[:planned]):
            try:
                file_info = await self.upload_rich_card(path, key, source_card, url)
            except Exception as error:
                LOG.warning('stage=richmedia-upload success=false status=%s code=%s exception=%s',
                            getattr(error, 'status', None), getattr(error, 'code', None), type(error).__name__)
                failed_labels.append(labels[index])
            else:
                LOG.info('stage=richmedia-upload success=true')
                files.append(file_info)
        total = len(fallback_images)
        sent_so_far = len(files)
        failed_text = '、'.join(failed_labels)
        if total == 0:
            notice = '卡图暂无法显示。'
        elif planned == 0:
            notice = '卡图暂无法显示（回复额度不足）。'
        elif not files:
            notice = '卡图暂无法显示。'
            if failed_text:
                notice += f'（{failed_text}卡图上传失败）'
        elif planned == total:
            if failed_text:
                notice = f'卡图共 {total} 张，已发送 {sent_so_far} 张；{failed_text}卡图上传失败，暂无法显示。'
            elif total > 1:
                notice = f'卡图见下条（共 {total} 张）'
            else:
                notice = '卡图见下条'
        elif failed_text:
            notice = (f'卡图共 {total} 张，受回复额度限制仅发送 {sent_so_far} 张；'
                      f'{failed_text}卡图上传失败，暂无法显示。')
        else:
            omitted = '、'.join(labels[planned:])
            notice = (f'卡图共 {total} 张，受回复额度限制仅发送 {sent_so_far} 张；'
                      f'未发送：{omitted}。')
        scene = 'group' if key[0].startswith('GROUP') else 'c2c'
        display_card = card_with_guidance(card, scene, 'keyboard' in payload, self.card_button_mode)
        text = escape_markdown(card_heading(display_card)) + '\n\n' + escape_markdown(display_card.get('text', '')).replace('\n', '  \n')
        if valid_https_url(card.get('source_url')):
            text += '\n\n[来源](' + card['source_url'] + ')'
        text += '\n\n' + notice
        text_payload = {'msg_type': 2, 'markdown': {'content': text},
                        **reply_reference(key, msgid), 'msg_seq': attempted + 1}
        if 'keyboard' in payload:
            text_payload['keyboard'] = payload['keyboard']
        attempted += 1
        self.record_card_attempt(key, attempted)
        sent = 0
        try:
            await self.send(path, text_payload)
        except Exception as error:
            LOG.warning('stage=text-markdown success=false code=%s exception=%s',
                        getattr(error, 'code', None), type(error).__name__)
            if (isinstance(error, QQError) and error.code in fatal_codes) or attempted >= limit:
                LOG.info('stage=fallback-images planned=%d sent=%d limit=%d', planned, sent, limit)
                return
        else:
            self.sent_parts.setdefault(key, set()).add(attempted)
            await asyncio.to_thread(self.interactions.append, self.send_log_event(key, attempted, 'sent', False, user_openid))
            LOG.info('stage=text-markdown success=true')
            for file_info in files:
                if attempted >= limit:
                    break
                attempted += 1
                self.record_card_attempt(key, attempted)
                media = {'msg_type': 7, 'media': {'file_info': file_info},
                         **reply_reference(key, msgid), 'msg_seq': attempted}
                try:
                    await self.send(path, media)
                except Exception as error:
                    LOG.warning('stage=richmedia-send success=false status=%s code=%s exception=%s',
                                getattr(error, 'status', None), getattr(error, 'code', None), type(error).__name__)
                else:
                    self.sent_parts.setdefault(key, set()).add(attempted)
                    await asyncio.to_thread(self.interactions.append, self.send_log_event(key, attempted, 'sent', True, user_openid))
                    LOG.info('stage=richmedia-send success=true')
                    sent += 1
            LOG.info('stage=fallback-images planned=%d sent=%d limit=%d', planned, sent, limit)
            return
        attempted += 1
        self.record_card_attempt(key, attempted)
        plain = {'msg_type': 0, 'content': result + '\n卡图暂无法显示',
                 **reply_reference(key, msgid), 'msg_seq': attempted}
        try:
            await self.send(path, plain)
        except Exception as error:
            LOG.warning('stage=text-plain success=false code=%s exception=%s',
                        getattr(error, 'code', None), type(error).__name__)
        else:
            self.sent_parts.setdefault(key, set()).add(attempted)
            await asyncio.to_thread(self.interactions.append, self.send_log_event(key, attempted, 'sent', False, user_openid))
            LOG.info('stage=text-plain success=true')
        LOG.info('stage=fallback-images planned=%d sent=%d limit=%d', planned, sent, limit)

    async def send_card(self, path, card, result, msgid, key, user_openid=None, seq_offset=0, single_attempt=False):
        """Send a card as Markdown; only a platform send rejection falls back to split."""
        mode = self.card_reply_mode
        seq_offset = max(seq_offset, max(self.sent_parts.get(key, set()), default=0),
                         self.card_attempted.get(key, 0))
        scene = 'group' if key[0].startswith('GROUP') else 'c2c'
        attempted = seq_offset
        error_code = None
        degradation_error = None
        upright_failed = False
        materialized_card = card
        if not single_attempt and mode == 'markdown' and self.card_unavailable_until.get(scene, (0,))[0] > time.monotonic():
            mode = 'split'
            error_code = self.card_unavailable_until[scene][1]

        is_chinese_face = card.get('language') in ('中文', 'zh', '双语', 'both')
        needs_upright = card.get('orientation') == 'landscape' and is_chinese_face
        if mode == 'markdown' and (needs_upright or card_needs_media(card)):
            if self.card_material_unavailable_until.get(scene, 0) > time.monotonic():
                upright_failed = True
            else:
                try:
                    materialized_card = await self.materialize_card_images(card, scope=(scene, key[1]))
                except Exception as error:
                    self.log_card_pipeline_error('materialize', error)
                    self.card_material_unavailable_until[scene] = time.monotonic() + 600
                    upright_failed = True
                if upright_failed and card.get('orientation') == 'landscape':
                    raw_images = list(dict.fromkeys(card.get('image_urls') or [card.get('image_url')]))
                    notice = '卡图为竖向原图'
                    fallback_text = card.get('text', '')
                    if notice not in fallback_text:
                        fallback_text = fallback_text + '\n' + notice
                    materialized_card = {**card,
                        'image_url': raw_images[0] if raw_images else card.get('image_url'),
                        'image_urls': raw_images, 'text': fallback_text,
                        'image_orientation': 'portrait',
                        'image_orientations': ['portrait'] + ['landscape'] * max(0, len(raw_images) - 1)}
                    if notice not in result:
                        result = result + '\n' + notice

        if mode in ('markdown', 'tuwen') and seq_offset < reply_limit(key):
            payload = None
            try:
                keyboard = card_keyboard(card, self.card_button_mode, scene) if mode == 'markdown' and card.get('language') else None
                has_keyboard = bool(keyboard and self.keyboard_unavailable_until.get(scene, 0) <= time.monotonic())
                display_card = card_with_guidance(materialized_card, scene, has_keyboard, self.card_button_mode)
                payload = card_payload(display_card, mode, msgid, seq_offset + 1)
                if key[0].endswith('_INTERACTION'):
                    payload.pop('msg_id', None)
                    payload['event_id'] = msgid
                if has_keyboard:
                    payload['keyboard'] = keyboard
                attempted = seq_offset + 1
                self.record_card_attempt(key, attempted)
                await self.send(path, payload)
            except Exception as error:
                if isinstance(error, QQError) and error.code in (40034025, 40034026, 40034027):
                    if single_attempt:
                        raise
                    LOG.warning('stage=markdown-send success=false code=%s', error.code)
                    return
                if (mode == 'markdown' and isinstance(error, QQError)
                        and error.code in (40034141, 40034004) and payload):
                    LOG.warning('stage=markdown-image success=false code=%s', error.code)
                    await self.retry_card_image_transfer(path, materialized_card, card_guidance(card, scene) + '\n' + result, msgid, key, payload, attempted, user_openid, source_card=card)
                    return
                if single_attempt:
                    raise
                if isinstance(error, QQError) and payload and 'keyboard' in payload and attempted < reply_limit(key):
                    self.log_card_pipeline_error('markdown-keyboard', error)
                    attempted += 1
                    self.record_card_attempt(key, attempted)
                    plain_payload = {k: v for k, v in payload.items() if k != 'keyboard'}
                    plain_payload['markdown'] = card_payload(
                        card_with_guidance(materialized_card, scene), mode, msgid, attempted)['markdown']
                    plain_payload['msg_seq'] = attempted
                    try:
                        await self.send(path, plain_payload)
                    except Exception as retry_error:
                        error = retry_error
                    else:
                        self.keyboard_unavailable_until[scene] = time.monotonic() + 300
                        self.sent_parts.setdefault(key, set()).add(attempted)
                        await asyncio.to_thread(self.interactions.append,
                            self.send_log_event(key, attempted, 'sent', True, user_openid))
                        LOG.info('查卡模式=markdown-without-keyboard')
                        return
                degradation_error = error
                self.log_card_pipeline_error('markdown-send', error)
                if isinstance(error, QQError):
                    error_code = error.code if error.code is not None else error.status
                    self.status(last_error='QQError', last_error_code=error_code)
                    if mode == 'markdown' and error.code in (304036, 40034127):
                        self.card_unavailable_until[scene] = (time.monotonic() + 300, error.code)
            else:
                self.sent_parts.setdefault(key, set()).add(attempted)
                if len(self.sent_parts) > 5000:
                    self.sent_parts.popitem(last=False)
                await asyncio.to_thread(self.interactions.append,
                    self.send_log_event(key, attempted, 'sent', True, user_openid))
                LOG.info('查卡模式=%s', mode)
                return

        if degradation_error is not None:
            logged_type = type(degradation_error).__name__
            logged_message = self.safe_message(getattr(degradation_error, 'message', None)
                                               or str(degradation_error)) or '(无错误消息)'
            logged_code = getattr(degradation_error, 'code', None)
        else:
            logged_type = 'MarkdownUnavailable'
            logged_message = 'Markdown 未发送'
            logged_code = error_code
        LOG.warning('查卡降级 exception=%s code=%s message=%s',
                    logged_type, logged_code, logged_message)
        remaining = reply_limit(key) - attempted
        images = list(dict.fromkeys(url for url in
                       (card.get('image_urls') or [card.get('image_url')]) if valid_https_url(url)))[:2]
        split_data = []
        for image_index, image_url in enumerate(images):
            rotate = needs_upright and image_index == 0
            if upright_failed or not rotate:
                split_data.append(None)
                continue
            try:
                image_data = await asyncio.to_thread(load_card_image, image_url, rotate)
            except Exception as image_error:
                self.log_card_pipeline_error('rotate', image_error)
                upright_failed = True
                self.card_material_unavailable_until[scene] = time.monotonic() + 600
                split_data.append(None)
            else:
                split_data.append(image_data)
        result = card_guidance(card, scene) + '\n' + result
        if upright_failed and '卡图为竖向原图' not in result:
            result = result + '\n卡图为竖向原图'
        reserve = min(len(images), max(0, remaining - 1))
        await self.send_reply(path, result, msgid, key, user_openid,
                              seq_offset=attempted, reserve=reserve, track_attempts=True)
        completed = self.sent_parts.get(key, set())
        image_seq = max(attempted, self.card_attempted.get(key, 0), max(completed, default=0)) + 1
        for image_index, image_url in enumerate(images):
            if image_seq > reply_limit(key):
                break
            try:
                self.record_card_attempt(key, image_seq)
                await self.send_image(path, image_url, msgid, key, image_seq, user_openid,
                                      image_data=split_data[image_index])
                self.sent_parts.setdefault(key, set()).add(image_seq)
            except Exception as image_error:
                await asyncio.to_thread(self.interactions.append,
                    self.send_log_event(key, image_seq,
                        'unconfirmed' if isinstance(image_error, asyncio.TimeoutError) else 'failed',
                        True, user_openid))
                self.log_card_pipeline_error('split-send', image_error)
            image_seq += 1

    def notification_config(self):
        try:
            return notify_store.load_config(allow_missing=True)
        except Exception as error:
            if not self.notify_warning_logged:
                LOG.warning('通知配置无效，通知功能已跳过 (%s)', type(error).__name__)
                self.notify_warning_logged = True
            return None

    async def notify_reply(self, path, msgid, key, user_openid, text, seq_offset=0):
        try:
            await self.send_reply(path, text, msgid, key, user_openid,
                                  seq_offset=seq_offset)
            return True
        except Exception as error:
            LOG.warning('通知回复发送失败 (%s)', type(error).__name__)
            return False

    async def send_queued_notifications(self, path, msgid, key, user_openid,
                                        seq_offset=0, limit=3):
        """Passively flush queued notifications to the bound OpenID only."""
        config = self.notification_config()
        if (not config or not config.get('openid')
                or not notify_store.verify_code(user_openid, config['openid'])):
            return 0, 0
        store = notify_store.NotifyStore()
        try:
            queued = store.count()
        except Exception as error:
            LOG.warning('通知队列读取失败 (%s)', type(error).__name__)
            return 0, 0
        sent = 0

        async def send_text(text):
            nonlocal sent
            await self.send_reply(path, text, msgid, key, user_openid,
                                  seq_offset=seq_offset + sent)
            sent += 1

        try:
            await notify_sender.flush_passive(store, send_text, limit=limit)
        except Exception as error:
            LOG.warning('通知队列补发失败 (%s)', type(error).__name__)
        return sent, queued

    async def notification_preflush(self, path, msgid, key, user_openid, content):
        if content.startswith(('查卡', '搜索', '帮助', '/')):
            return 0
        config = self.notification_config()
        if (not config or not config.get('enabled') or not config.get('openid')
                or not notify_store.verify_code(user_openid, config['openid'])):
            return 0
        sent, _ = await self.send_queued_notifications(
            path, msgid, key, user_openid, limit=1)
        return sent

    async def handle_notification_command(self, content, typ, path, msgid, key,
                                          user_openid):
        command, argument = notification_command(content)
        if command is None:
            return False
        if typ.startswith('GROUP'):
            await self.notify_reply(path, msgid, key, user_openid,
                                    '通知绑定和通知补发仅支持私聊。')
            return True
        config = self.notification_config()
        if command == 'bind':
            if not config:
                await self.notify_reply(path, msgid, key, user_openid,
                                        '通知功能尚未配置。')
                return True
            if not argument:
                await self.notify_reply(path, msgid, key, user_openid,
                                        '请发送 /通知绑定 <绑定码>。')
                return True
            if not config.get('bind_code'):
                message = ('通知已绑定。' if notify_store.verify_code(
                    user_openid, config.get('openid', ''))
                    else '绑定码无效或已使用。')
                await self.notify_reply(path, msgid, key, user_openid, message)
                return True
            if not notify_store.verify_code(argument, config['bind_code']):
                await self.notify_reply(path, msgid, key, user_openid,
                                        '绑定码无效或已使用。')
                return True
            try:
                notify_store.bind_openid(user_openid, config['path'])
            except Exception as error:
                LOG.warning('通知绑定写入失败 (%s)', type(error).__name__)
                await self.notify_reply(path, msgid, key, user_openid,
                                        '通知绑定失败，请稍后重试。')
            else:
                await self.notify_reply(
                    path, msgid, key, user_openid,
                    '通知绑定成功。资料更新时会在此私聊提醒；'
                    '发送 /通知 可查看排队通知。')
            return True

        if not config:
            await self.notify_reply(path, msgid, key, user_openid,
                                    '通知功能尚未配置。')
            return True
        if not config.get('openid'):
            await self.notify_reply(path, msgid, key, user_openid,
                                    '尚未绑定通知。请先发送 /通知绑定 <绑定码>。')
            return True
        if not notify_store.verify_code(user_openid, config['openid']):
            await self.notify_reply(path, msgid, key, user_openid,
                                    '当前账号未绑定通知。')
            return True
        sent, queued = await self.send_queued_notifications(
            path, msgid, key, user_openid, limit=3)
        remaining = max(0, queued - sent)
        if sent == 0:
            message = '暂无排队通知。' if queued == 0 else '通知补发失败，请稍后重试。'
            await self.notify_reply(path, msgid, key, user_openid, message)
        elif remaining:
            await self.notify_reply(
                path, msgid, key, user_openid,
                f'还有 {remaining} 条待补发，再次发送 /通知 继续。',
                seq_offset=sent)
        return True

    async def dispatch_interaction(self, data, event_id=None):
        if not isinstance(data,dict) or data.get('type') not in (11, 12):
            return
        if data.get('type') == 12 and data.get('scene') != 'c2c':
            return
        interaction_id=data.get('id')
        if not isinstance(interaction_id,str) or not interaction_id or len(interaction_id)>256:
            return
        if interaction_id in self.interaction_seen:
            return  # The platform permits only one acknowledgement per interaction ID.
        self.interaction_seen[interaction_id]=None
        if len(self.interaction_seen)>5000:
            self.interaction_seen.popitem(last=False)
        if data.get('type') == 12:
            started = time.monotonic()
            try:
                await asyncio.wait_for(self.request('PUT', '/interactions/' + quote(interaction_id, safe=''),
                                                    json={'code': 0}, retry_errors=False), timeout=2.5)
            except Exception as error:
                LOG.warning('stage=menu-ack success=false status=%s code=%s exception=%s elapsed_ms=%d',
                            getattr(error, 'status', None), getattr(error, 'code', None),
                            type(error).__name__, int((time.monotonic()-started)*1000))
            else:
                LOG.info('stage=menu-ack success=true elapsed_ms=%d', int((time.monotonic()-started)*1000))
            return
        scene=data.get('scene')
        target=data.get('group_openid') if scene=='group' else data.get('user_openid') if scene=='c2c' else None
        member=data.get('group_member_openid') if scene=='group' else target
        inner=data.get('data')
        resolved=inner.get('resolved') if isinstance(inner,dict) else None
        value=resolved.get('button_data') if isinstance(resolved,dict) else None
        page_match=re.fullmatch(r'pg:(\d{1,2}):([0-9a-f]{8})',value) if isinstance(value,str) else None
        match=re.fullmatch(r'lang:(en|zh|both):([A-Za-z0-9-]{1,40}(?:/[A-Za-z0-9-]{1,20})?)',value) if page_match is None and isinstance(value,str) and len(value)<=70 else None
        code=0
        now=time.monotonic()
        click_key=None
        page_pending=None
        page_number=None
        page_choice_key=None
        expired_notice=False
        if page_match is not None:
            if (not isinstance(target,str) or not target
                    or not isinstance(member,str) or not member):
                code=1
            else:
                page_number=int(page_match.group(1))
                page_choice_key=(target,member) if scene=='group' else (target,)
                page_pending=self.pending.get(page_choice_key)
                had_pending=page_pending is not None
                if page_pending is not None and page_pending.get('expires',0)<=now:
                    self.pending.pop(page_choice_key,None)
                    page_pending=None
                if (page_pending is None
                        or page_pending.get('nonce')!=page_match.group(2)):
                    code=1
                    expired_notice=scene!='group' or had_pending
                    page_pending=None
                elif page_number<1 or page_number>candidate_page_count(page_pending['results']):
                    code=1
                    page_pending=None
                else:
                    message_id=resolved.get('message_id')
                    if not isinstance(message_id,str) or not message_id or len(message_id)>256:
                        message_id=page_match.group(2)
                    click_key=(scene,target,member,message_id,page_match.group(2),str(page_number))
                    previous=self.interaction_clicks.get(click_key)
                    if previous is not None and now-previous<2:
                        code=3
                    elif any(k[:3]==(scene,target,member) and now-t<0.5
                             for k,t in self.interaction_clicks.items()):
                        code=2
                    elif page_choice_key in self.paging_inflight:
                        code=2
        elif (not match or match.group(2).casefold() not in CARD_CODES
                or not isinstance(target,str) or not target or not isinstance(member,str) or not member):
            code=1
        elif code == 0:
            message_id=resolved.get('message_id')
            if not isinstance(message_id,str) or not message_id or len(message_id)>256:
                message_id=match.group(2)
            click_key=(scene,target,member,message_id,match.group(1),match.group(2))
            previous=self.interaction_clicks.get(click_key)
            if previous is not None and now-previous<2:
                code=3
            else:
                user_key=(scene,target,member)
                if any(k[:3]==user_key and now-t<0.5 for k,t in self.interaction_clicks.items()):
                    code=2
        if code==0:
            self.interaction_clicks[click_key]=now
            while len(self.interaction_clicks)>5000:
                self.interaction_clicks.popitem(last=False)
        ack_failed = False
        ack_started = time.monotonic()
        try:
            await asyncio.wait_for(self.request('PUT','/interactions/'+quote(interaction_id,safe=''),
                                                json={'code':code},retry_errors=False),timeout=2.5)
        except Exception as error:
            LOG.info('互动确认耗时 ms=%d success=false', int((time.monotonic()-ack_started)*1000))
            self.log_card_pipeline_error('interaction-ack', error)
            # A definite QQ HTTP rejection still gets one passive reply attempt.
            # Transport failures/timeouts have unknown acknowledgement state; stop there.
            if code != 0 or not isinstance(error, QQError):
                return
            ack_failed = True
        else:
            LOG.info('互动确认耗时 ms=%d success=true', int((time.monotonic()-ack_started)*1000))
        if code:
            if (page_match is not None and expired_notice
                    and isinstance(event_id, str) and event_id and len(event_id) <= 256):
                typ='GROUP_INTERACTION' if scene=='group' else 'C2C_INTERACTION'
                key=(typ,target,event_id)
                path=f'/v2/{"groups" if scene=="group" else "users"}/{quote(target,safe="")}/messages'
                try:
                    await self.send_reply(path,'候选已过期（2 分钟），请重新发送 查卡 卡名。',
                                          event_id,key,member)
                except Exception as error:
                    self.log_card_pipeline_error('interaction-page-expired', error)
            return
        if not isinstance(event_id, str) or not event_id or len(event_id) > 256:
            LOG.warning('互动回复缺少外层事件 ID，跳过发送')
            return
        if page_pending is not None:
            if page_number == page_pending.get('page'):
                return
            choice_key=page_choice_key
            self.paging_inflight.add(choice_key)
            try:
                typ='GROUP_INTERACTION' if scene=='group' else 'C2C_INTERACTION'
                key=(typ,target,event_id)
                path=f'/v2/{"groups" if scene=="group" else "users"}/{quote(target,safe="")}/messages'
                await self.send_candidates(path,candidate_page_prompt(page_pending),
                                           page_pending['results'],event_id,key,member,
                                           allow_zero=bool(page_pending.get('allow_zero')),
                                           page=page_number,pending=page_pending)
            except Exception as error:
                self.log_card_pipeline_error('interaction-page', error)
            finally:
                self.paging_inflight.discard(choice_key)
            return
        try:
            cards=await asyncio.to_thread(migrated_search,'card',card_name=match.group(2),limit=1)
            if not cards or str(cards[0].get('code','')).casefold()!=match.group(2).casefold():
                return
            card=await enrich_card(cards[0],{'en':'英文', 'zh':'中文', 'both':'双语'}[match.group(1)])
            typ='GROUP_INTERACTION' if scene=='group' else 'C2C_INTERACTION'
            key=(typ,target,event_id)
            path=f'/v2/{"groups" if scene=="group" else "users"}/{quote(target,safe="")}/messages'
            result=f"{card.get('title','')}（{card.get('code','')}）\n{card.get('text','')}\n来源：{card.get('source_url','')}"
            if card.get('image_url'):
                await self.send_card(path,card,result,event_id,key,member, single_attempt=ack_failed)
            elif ack_failed:
                result = card_guidance(card, scene) + '\n' + result
                await self.send(path, {'msg_type': 0, 'content': result, 'event_id': event_id, 'msg_seq': 1})
            else:
                result = card_guidance(card, scene) + '\n' + result
                await self.send_reply(path,result,event_id,key,member)
        except Exception as error:
            self.log_card_pipeline_error('interaction-reply', error)

    _LAST_DATA_CHECK = 0.0
    _DATA_CHECK_INTERVAL = 30.0
    _DATA_RELOAD_LOCK = __import__('threading').Lock()

    def maybe_reload_data(self, force=False):
        now = time.monotonic()
        if not force and (now - self._LAST_DATA_CHECK) < self._DATA_CHECK_INTERVAL:
            return False
        with self._DATA_RELOAD_LOCK:
            now = time.monotonic()
            if not force and (now - self._LAST_DATA_CHECK) < self._DATA_CHECK_INTERVAL:
                return False
            self._LAST_DATA_CHECK = now
            try:
                import card_mentions as _cm
                import referee as _ref
                import riftsearch as _rs
                if _rs.reload_if_changed():
                    _cm.reload_if_changed()
                    _CARD_DETAIL_CACHE.clear()
                    with _CARD_IMAGE_MEM_CACHE_LOCK:
                        _CARD_IMAGE_MEM_CACHE.clear()
                    global MIGRATED_DATA, CARD_CODES
                    MIGRATED_DATA = _rs.DATA
                    CARD_CODES = {
                        str(c.get('publicCode') or c.get('code') or '').casefold()
                        for c in (_rs.DATA.get('cards') or [])
                        if c.get('publicCode') or c.get('code')
                    }
                    if hasattr(_ref, '_CORE_RULEBOOK_TEXT'):
                        _ref._CORE_RULEBOOK_TEXT = None
                    if hasattr(_ref, '_RETRIEVE_CARD_CACHE'):
                        _ref._RETRIEVE_CARD_CACHE.clear()
                    return True
            except Exception as error:
                LOG.warning('资料热重载异常，继续使用当前版本: %s', type(error).__name__)
            return False

    async def dispatch(self, event):
        self.maybe_reload_data()
        if event.get('t') == 'INTERACTION_CREATE':
            event_id = event.get('id')
            data = event.get('d')
            inner_id = data.get('id') if isinstance(data, dict) else None
            present = isinstance(event_id, str) and bool(event_id)
            prefixed = present and event_id.startswith('INTERACTION_CREATE:')
            matches = prefixed and isinstance(inner_id, str) and event_id[len('INTERACTION_CREATE:'):] == inner_id
            LOG.info('互动事件标识 outer_present=%s prefix=%s matches_inner=%s', present, prefixed, matches)
            await self.dispatch_interaction(data, event_id)
            return
        typ, data = event.get('t'), event.get('d') or {}
        if typ not in ('GROUP_AT_MESSAGE_CREATE', 'C2C_MESSAGE_CREATE') or not isinstance(data, dict):
            return
        msgid = data.get('id')
        target = data.get('group_openid') if typ.startswith('GROUP') else (data.get('author') or {}).get('user_openid')
        author = data.get('author') or {}
        member = author.get('member_openid') or author.get('user_openid') or ''
        if not msgid or not target or not isinstance(data.get('content'), str):
            return
        key = (typ, target, msgid)
        if key in self.seen:
            return
        self.seen[key] = None
        if len(self.seen) > 5000:
            self.seen.popitem(last=False)
        kind = 'groups' if typ.startswith('GROUP') else 'users'
        path = f'/v2/{kind}/{quote(target, safe="")}/messages'
        started=time.monotonic()
        chat_type='group' if typ.startswith('GROUP') else 'private'
        logged_text = ('[通知绑定命令]' if '/通知绑定' in data['content']
                       else data['content'])
        await asyncio.to_thread(self.interactions.append, {'event':'start','timestamp':datetime.now(timezone.utc).isoformat(),'chat_type':chat_type,'group_openid':target if typ.startswith('GROUP') else None,'user_openid':member or target,'message_id':msgid,'interaction_id':msgid,'processing_type':'incoming','original_text':logged_text})
        reply_prefix=0
        response_sent=False
        card_result=None
        candidate_results=None
        candidate_prompt=False
        candidate_allow_zero=False
        candidate_page_number=1
        card_resolution={'counts': {'resolved': 0, 'ambiguous': 0,
                                    'strong_unknown': 0, 'weak_unknown': 0}, 'codes': []}
        help_menu=False
        card_without_image=False
        followup=[]
        judged_question=''
        ruled=False
        judge_failure={}
        model_active=bool(self.credentials.get('LLM_BASE_URL') and self.credentials.get('LLM_MODEL'))
        fallback_config = resolve_fallback_config(self.credentials)
        reasoning_effort, reasoning_policies = normalize_reasoning_config(self.credentials, warn=False)
        model_router = ModelRouter(self.credentials.get('LLM_MODEL', ''),
                                   deadline=started + 240,
                                   fallback_models=fallback_config,
                                   reasoning_effort=reasoning_effort,
                                   reasoning_effort_policies=reasoning_policies)
        async def announce_model_request():
            nonlocal reply_prefix
            queued=self.model_gate.locked()
            await self.send_reply(path,'收到，正在查阅资料。通常一分钟内回复，复杂问题可能要两到四分钟，请稍等。',msgid,key,member or target,seq_offset=reply_prefix)
            reply_prefix+=1
            if queued:
                await self.send_reply(path,'当前请求较多，已加入队列。',msgid,key,member or target,seq_offset=reply_prefix)
                reply_prefix+=1
        async def run_model_judge(prompt, classify=True):
            nonlocal judged_question, ruled
            judged_question=prompt
            async with self.model_gate:
                judge=Judge(self.entries,self.session,self.credentials.get('LLM_BASE_URL',''),self.credentials.get('LLM_API_KEY',''),self.credentials.get('LLM_MODEL',''),search_tool=migrated_search,router=model_router)
                evidence=None
                if model_active:
                    evidence=await asyncio.to_thread(retrieve_multi_source_evidence,
                                                     prompt,total_limit=INITIAL_EVIDENCE_LIMIT,search_tool=migrated_search)
                if model_active and classify and not evidence:
                    # A bare follow-up looks off-topic without the question it refers to.
                    scope=await judge.classify_question(
                        '\n'.join(['上一个问题：'+item['question'] for item in followup[-1:]]+[prompt]))
                    if scope is False:
                        return '这个问题不属于 Riftbound 规则、卡牌或勘误范围，我无法据此作答。'
                    if scope is None:
                        return model_router.failure_message()
                if model_active and self.shared_judge_url:
                    try:
                        reply=await self.ask_shared_judge(
                            prompt, followup, max(10, 240-(time.monotonic()-started)), judge_failure)
                        ruled=isinstance(reply, CitationAnswer) and reply.ruling
                        return reply
                    except (aiohttp.ClientOSError, aiohttp.ServerDisconnectedError) as error:
                        LOG.warning('共享裁判服务连接失败，改用本地裁判 (%s)', type(error).__name__)
                reply=(await judge.reply(prompt,initial_evidence=evidence,context_prefix=format_context(followup))
                       if model_active else await judge.reply(prompt))
                ruled=isinstance(reply, CitationAnswer) and reply.ruling
                return reply
        async def recognize_question_mentions(question, rule_mentions, context_card=None):
            """Use a short semantic pass; catalog validation remains authoritative."""
            started_semantic = time.monotonic()
            reason = ''
            retried = False
            semantic_metrics = {}
            semantic_budget = 0.0
            if can_skip_semantic_recognition(rule_mentions, question):
                stats={'status': 'skipped', 'reason': 'all_rule_mentions_exact', 'elapsed_ms': 0.0}
                self.semantic_recognition_stats.append(stats)
                if len(self.semantic_recognition_stats) > 1000:
                    del self.semantic_recognition_stats[:-1000]
                LOG.info('stage=semantic status=skipped reason=all_rule_mentions_exact '
                         'elapsed_ms=0.0 budget_s=0.0')
                return rule_mentions, True
            if not model_active or not self.session:
                reason = 'unconfigured'
            else:
                layer_timeout = semantic_layer_timeout()
                remaining = 240 - (time.monotonic() - started)
                semantic_budget = semantic_timeout_budget(
                    len(model_router.models) - model_router.current_index, remaining,
                    layer_timeout)
                if semantic_budget < 5:
                    reason = 'budget'
                else:
                    semantic_deadline = time.monotonic() + semantic_budget
                    async def request_semantics(request_budget):
                        gate_started = time.monotonic()
                        await self.model_gate.acquire()
                        semantic_metrics['queue_wait_ms'] = round((time.monotonic() - gate_started) * 1000, 1)
                        try:
                            judge = Judge(self.entries, self.session,
                                          self.credentials.get('LLM_BASE_URL', ''),
                                          self.credentials.get('LLM_API_KEY', ''),
                                          self.credentials.get('LLM_MODEL', ''),
                                          search_tool=migrated_search, router=model_router)
                            context = [context_card] if context_card else []
                            try:
                                return await judge.identify_card_mentions(
                                    question, context,
                                    timeout=min(layer_timeout, request_budget))
                            finally:
                                semantic_metrics.update(judge.last_semantic_request_metrics)
                        finally:
                            self.model_gate.release()
                    async def semantic_attempt(request_budget):
                        return await asyncio.wait_for(request_semantics(request_budget),
                                                      timeout=request_budget)
                    try:
                        semantic = await semantic_attempt(semantic_budget)
                        merged = merge_semantic_mentions(question, rule_mentions, semantic,
                                                         MIGRATED_DATA['cards'])
                    except asyncio.TimeoutError:
                        reason = 'timeout'
                    except Exception as error:
                        reason = (error.category if isinstance(error, ModelFailure) else
                                  'http_error' if isinstance(error, (aiohttp.ClientError, QQError)) else
                                  'invalid_json' if isinstance(error, (ValueError, KeyError, TypeError)) else
                                  'request_error')
                        # Log only a fixed category; never include question, identities,
                        # endpoint, response body, or exception text.
                    else:
                        elapsed_ms = round((time.monotonic() - started_semantic) * 1000, 1)
                        self.semantic_recognition_stats.append({'status': 'ok', 'elapsed_ms': elapsed_ms,
                                                                 **semantic_metrics})
                        if len(self.semantic_recognition_stats) > 1000:
                            del self.semantic_recognition_stats[:-1000]
                        LOG.info('stage=semantic status=ok reason=none elapsed_ms=%.1f budget_s=%.1f',
                                 elapsed_ms, semantic_budget)
                        return merged, False
                    remaining_budget = semantic_deadline - time.monotonic()
                    if (reason in SEMANTIC_RETRYABLE_REASONS
                            and remaining_budget >= SEMANTIC_RETRY_MIN_REMAINING_SECONDS):
                        retried = True
                        try:
                            semantic = await semantic_attempt(remaining_budget)
                            merged = merge_semantic_mentions(question, rule_mentions, semantic,
                                                             MIGRATED_DATA['cards'])
                        except asyncio.TimeoutError:
                            reason = 'timeout'
                        except Exception as error:
                            reason = (error.category if isinstance(error, ModelFailure) else
                                      'http_error' if isinstance(error, (aiohttp.ClientError, QQError)) else
                                      'invalid_json' if isinstance(error, (ValueError, KeyError, TypeError)) else
                                      'request_error')
                        else:
                            elapsed_ms = round((time.monotonic() - started_semantic) * 1000, 1)
                            self.semantic_recognition_stats.append({
                                'status': 'ok', 'elapsed_ms': elapsed_ms,
                                'retried': True, **semantic_metrics})
                            if len(self.semantic_recognition_stats) > 1000:
                                del self.semantic_recognition_stats[:-1000]
                            LOG.info('stage=semantic status=ok reason=none elapsed_ms=%.1f budget_s=%.1f',
                                     elapsed_ms, semantic_budget)
                            return merged, False
            elapsed_ms = round((time.monotonic() - started_semantic) * 1000, 1)
            stats = {'status': 'fallback', 'reason': reason, 'elapsed_ms': elapsed_ms}
            if retried:
                stats['retried'] = True
            if model_active:
                stats.update(semantic_metrics)
            self.semantic_recognition_stats.append(stats)
            if len(self.semantic_recognition_stats) > 1000:
                del self.semantic_recognition_stats[:-1000]
            LOG.info('stage=semantic status=fallback reason=%s elapsed_ms=%.1f budget_s=%.1f',
                     reason, elapsed_ms, semantic_budget)
            return rule_mentions, True
        try:
            content=re.sub(r'<@!?[^>]+>|<faceType=[^>]*>', '', data['content'],flags=re.I).strip()
            content=re.sub(r'^@[^\s]+\s*', '', content).strip()
            content=normalize_panel_command(content)
            incoming_content=content
            if await self.handle_notification_command(
                    content, typ, path, msgid, key, member or target):
                await asyncio.to_thread(self.interactions.append, {
                    'event': 'finish',
                    'timestamp': datetime.now(timezone.utc).isoformat(),
                    'chat_type': chat_type,
                    'group_openid': target if typ.startswith('GROUP') else None,
                    'user_openid': member or target,
                    'message_id': msgid, 'interaction_id': msgid,
                    'result': 'answered', 'processed_text': '',
                    'processing_type': 'notification-command',
                    'duration_ms': int((time.monotonic() - started) * 1000)})
                return
            if typ == 'C2C_MESSAGE_CREATE':
                reply_prefix += await self.notification_preflush(
                    path, msgid, key, member or target, content)
            selected_choice=None
            choice_key=(target,member) if typ.startswith('GROUP') and member else ((target, msgid, 'missing-member') if typ.startswith('GROUP') else (target,))
            pending=self.pending.get(choice_key)
            now=time.monotonic()
            history_key=(typ,target,member)
            history=self.card_history.get(history_key)
            if history and history['expires'] <= now:
                self.card_history.pop(history_key, None)
                history=None
            if pending and pending['expires']<=now:
                self.pending.pop(choice_key,None)
                pending=None
            page_command = candidate_page_command(content)

            async def verify_question(question, mentions, chosen, *, uncertain=False, recognition=None):
                """Confirm every ambiguous or strongly positioned card span before judging."""
                nonlocal candidate_allow_zero, candidate_prompt, card_resolution
                confirmed = [card for card in chosen if card.get('title') and card.get('code')]
                pending_mentions = []
                counts = {'resolved': 0, 'ambiguous': 0, 'strong_unknown': 0, 'weak_unknown': 0}
                for mention in mentions:
                    status = mention.get('status')
                    candidates = [card for card in (mention.get('candidates') or [])
                                  if card.get('title') and card.get('code')]
                    strong = (mention.get('semantic_card_mention') is True or
                              mention.get('interpretation') == '卡面资料缺失' or
                              (is_strong_card_position(question, mention.get('mention', '')) and
                               (bool(candidates) or looks_like_unknown_card_name(mention.get('mention', '')))) or
                              bool(candidates))
                    if status == 'resolved' and candidates:
                        confirmed.append(candidates[0])
                        counts['resolved'] += 1
                    elif status == 'ambiguous':
                        counts['ambiguous'] += 1
                        pending_mentions.append(dict(mention, candidates=candidates))
                    elif status == 'unknown' and strong:
                        counts['strong_unknown'] += 1
                        pending_mentions.append(dict(mention, candidates=candidates))
                    elif status == 'unknown':
                        counts['weak_unknown'] += 1
                    elif mention.get('interpretation') == '缺少历史指代' and not followup:
                        return '请提供所指卡牌的完整卡名或卡号。', None
                unique = {}
                for card in confirmed:
                    unique.setdefault((card.get('title'), card.get('code')), card)
                card_resolution = {
                    'counts': counts,
                    'codes': sorted({card.get('code') for card in unique.values()
                                     if card.get('code')})
                }
                if pending_mentions:
                    group = pending_mentions[0]
                    candidates = group['candidates']
                    name = group['mention']
                    candidate_allow_zero = group['status'] == 'unknown'
                    candidate_prompt = True
                    self.pending[choice_key] = {
                        'expires': time.monotonic()+120, 'results': candidates, 'question': question,
                        'flow': 'question', 'mention_flow': True,
                        'remaining_mentions': pending_mentions[1:], 'confirmed_cards': list(unique.values()),
                        'group_name': name, 'allow_zero': candidate_allow_zero,
                        'semantic_uncertain': uncertain,
                        'recognition': recognition, 'followup': followup,
                        'interpretations': [m['interpretation'] for m in mentions
                                            if m.get('interpretation') and m['status'] == 'resolved'],
                    }
                    prompt = ' @我 并回复编号' if typ.startswith('GROUP') else '回复编号'
                    if candidates:
                        lead = (f'「{name}」未在卡库中找到，可能是：' if group['status'] == 'unknown'
                                else f'问题中「{name}」对应多张卡牌，请确认：')
                    else:
                        lead = f'「{name}」尚未能确认是卡牌，请提供完整卡名或卡号。'
                    text = lead + f'\n请在两分钟内{prompt}：\n' + (
                        '0. 这不是卡牌，按原问题继续\n' if candidate_allow_zero else '') + '\n'.join(
                        f'{i+1}. {card_candidate_label(card)}' for i, card in enumerate(candidates))
                    return text, candidates
                lines = [f"已确认卡牌：{card.get('title','')}（{card.get('code','')}）"
                         for card in unique.values() if card.get('title') and card.get('code')]
                prompt = question[:max(0, 1950 - sum(len(line)+1 for line in lines))]
                if lines:
                    prompt += '\n' + '\n'.join(lines)
                if model_active:
                    await announce_model_request()
                reply = await asyncio.wait_for(run_model_judge(prompt),
                    timeout=max(1, 240-(time.monotonic()-started)))
                interpretations = [m['interpretation'] for m in mentions
                                   if m.get('interpretation') and m['status'] == 'resolved']
                if interpretations:
                    prefix = '\n'.join(interpretations) + '\n\n'
                    reply = (replace(reply, body=prefix + reply.body)
                             if isinstance(reply, CitationAnswer) else prefix + reply)
                if uncertain and unique:
                    names = '、'.join(f"{card['title']}（{card['code']}）" for card in unique.values())
                    note = (f'本次只按已确认卡牌【{names}】作答；若问题还涉及其他卡牌，'
                            '请发送完整卡名或卡号后重新提问。')
                    # Keep the uncertainty notice visible if the platform budget
                    # later truncates a long answer.
                    reply = (replace(reply, body=note + '\n\n' + reply.body)
                             if isinstance(reply, CitationAnswer) else note + '\n\n' + str(reply))
                return reply, None

            if content in ('中文','英文','双语') and not history:
                mention=' @我' if typ.startswith('GROUP') else ''
                notices={
                    '中文':f'两分钟内没有可切换的卡牌，请先发送 查卡 卡名{mention}',
                    '英文':f'No card is available to switch within two minutes. Please send 查卡 卡名 first.{mention}',
                    '双语':f'两分钟内没有可切换的卡牌，请先发送 查卡 卡名。\nNo card is available to switch within two minutes. Please send 查卡 卡名 first.{mention}',
                }
                result=notices[content]
                image=None
            elif content in ('中文','英文','双语') and history:
                card_result=await enrich_card(history['card'],content)
                self.card_history[history_key]={'card':history['card'],'expires':now+120}
                result=f"{card_heading(card_result)}\n{card_result.get('text','')}\n来源：{card_result.get('source_url','')}"
                image=card_result.get('image_url')
                if not image: card_without_image=True; card_result=None
            elif page_command is not None:
                if pending is None:
                    suffix = '（群聊请 @机器人）' if typ.startswith('GROUP') else ''
                    result = '候选已过期（2 分钟），请重新发送 查卡 卡名。' + suffix
                elif page_command < 1 or page_command > candidate_page_count(pending['results']):
                    result = f'页码超出范围（共 {candidate_page_count(pending["results"])} 页）。'
                else:
                    pending['page'] = page_command
                    candidate_page_number = page_command
                    candidate_prompt = True
                    candidate_allow_zero = bool(pending.get('allow_zero'))
                    candidate_results = pending['results']
                    result = candidate_page_prompt(pending)
                image = None
            elif re.fullmatch(r'\d+',content) and pending is None:
                result='没有待选择的候选或已过期（2 分钟）。'; image=None
            elif pending and pending['expires']>now and (re.fullmatch(r'\d+',content) or any(content.casefold()==x.get('title','').casefold() for x in pending['results'])):
                index=int(content)-1 if re.fullmatch(r'\d+',content) else next((i for i,x in enumerate(pending['results']) if content.casefold()==x.get('title','').casefold()),-1)
                if content == '0' and pending.get('mention_flow') and pending.get('allow_zero'):
                    selected_choice = content
                    self.pending.pop(choice_key, None)
                    followup = pending.get('followup') or []
                    remaining = list(pending.get('remaining_mentions', []))
                    remaining = [{'mention': '', 'status': 'resolved', 'candidates': [],
                                  'interpretation': value} for value in pending.get('interpretations', [])] + remaining
                    result, candidate_results = await verify_question(
                        pending['question'], remaining, pending.get('confirmed_cards', []),
                        uncertain=pending.get('semantic_uncertain', False))
                    image = None
                elif 0<=index<len(pending['results']):
                    selected_choice=content
                    selected=pending['results'][index]; self.pending.pop(choice_key,None)
                    followup=pending.get('followup') or []
                    if pending.get('flow')=='question' and pending.get('mention_flow'):
                        self.card_history[history_key] = {'card': selected, 'expires': now+120}
                        remaining = pending.get('remaining_mentions', [])
                        uncertain = pending.get('semantic_uncertain', False)
                        recognition = pending.get('recognition')
                        if recognition and not remaining:
                            # Every locally ambiguous name is settled; add what the model found meanwhile.
                            asked, task = recognition
                            merged, uncertain = await task
                            merged = settle_confirmed_cards(merged, followup)
                            remaining = [m for m in merged if m.get('mention') not in asked]
                            recognition = None
                        interpretations = pending.get('interpretations', [])
                        if interpretations:
                            remaining = [{'mention': '', 'status': 'resolved', 'candidates': [],
                                          'interpretation': value} for value in interpretations] + remaining
                        result, candidate_results = await verify_question(
                            pending['question'], remaining, pending.get('confirmed_cards', []) + [selected],
                            uncertain=uncertain, recognition=recognition)
                        image = None
                    elif pending.get('flow')=='question':
                        content=pending['question']+'\n已确认卡牌：'+selected['title']
                        remaining=await asyncio.to_thread(migrated_ambiguous_card_groups,content)
                        if remaining:
                            group=remaining[0]
                            candidate_results=group['results']
                            self.pending[choice_key]={'expires':time.monotonic()+120,'results':group['results'],
                                                      'question':content,'flow':'question','group_name':group['name'],
                                                      'followup':followup}
                            prompt=' @我 并回复编号' if typ.startswith('GROUP') else '回复编号'
                            result=f"还需确认「{group['name']}」对应的卡牌，请在两分钟内{prompt}：\n"+'\n'.join(
                                f"{i+1}. {card_candidate_label(x)}" for i,x in enumerate(group['results']))
                            image=None
                        else:
                            if model_active: await announce_model_request()
                            result=await asyncio.wait_for(run_model_judge(content),timeout=max(1,240-(time.monotonic()-started))); image=None
                    else:
                        if selected.get('kind')=='Card':
                            self.card_history[history_key]={'card':selected,'expires':now+120}
                            selected=await enrich_card(selected,pending.get('language','中文'))
                        image=selected.get('image_url')
                        if image:
                            result=f"{card_heading(selected)}\n{selected.get('text','')}\n来源：{selected.get('source_url','')}"
                            card_result=selected
                        elif selected.get('kind')=='Card':
                            card_without_image=True
                            result=f"{card_heading(selected)}\n{selected.get('text','')}\n来源：{selected.get('source_url','')}"
                        else:
                            result=CitationAnswer(f"[1] {selected.get('title','资料')}\n{selected.get('text','')}",
                                                  citation_records([selected]), ruling=False)
                else:
                    result='编号无效，请重新发送“查卡 卡名”或“搜索 关键词”。'; image=None
            elif content in ('查卡','搜索'):
                mention='（群聊请 @机器人）' if typ.startswith('GROUP') else ''
                result=(('用法：查卡 卡名或卡号，例如 查卡 金克丝 爆破狂人 或 查卡 OGN-030/298。' if content == '查卡'
                         else '用法：搜索 规则编号或关键词，例如 搜索 424.1 或 搜索 眩晕。') + mention)
                image=None
            elif content.casefold() in ('帮助','/help','help','你好','您好','在吗','在么','hi','hello','嗨','哈喽'):
                result=HELP_TEXT; image=None; help_menu=True
            elif (bug_detail := __import__('riftref_core.bug_report', fromlist=['parse_bug_command']).parse_bug_command(content)) is not None:
                from riftref_core.bug_report import record_bug_report
                if not bug_detail:
                    result='请在 bug 后写上具体问题描述，例如：bug 刚刚那题应先结算阿狸。'; image=None
                else:
                    chat_key=f'{chat_type}:{target}'
                    ctx_snapshot=self.recent_context.snapshot(chat_key, limit=5)
                    report_id, _ = await asyncio.to_thread(
                        record_bug_report,
                        log_path=self.bug_report_log,
                        bot='qq-official',
                        chat_type=chat_type,
                        chat_id=target,
                        user_id=member or target,
                        message_id=msgid,
                        detail=bug_detail,
                        recent_context=ctx_snapshot,
                        data_revision=str(DATA_SOURCE.get('revision') or ''),
                    )
                    result=f'已记录问题反馈（编号 {report_id}），问题描述与近期对话上下文已保存，感谢反馈！'; image=None
            elif content.startswith('查卡 '):
                language,card_query=card_query_language(content[3:])
                results=await asyncio.to_thread(migrated_search,'card',card_name=card_query,limit=6)
                if len(card_query)==1 and re.fullmatch(r'[㐀-鿿]',card_query):
                    names=list(dict.fromkeys(c.get('name','') for c in MIGRATED_DATA['cards'] if card_query in c.get('name','')))
                    existing={x.get('title') for x in results}
                    for name in names:
                        if name in existing or len(results)>=6:
                            continue
                        matches=await asyncio.to_thread(migrated_search,'card',card_name=name,limit=1)
                        if matches and matches[0].get('title') not in existing:
                            results.append(matches[0]); existing.add(matches[0].get('title'))
                    results.sort(key=lambda item: item.get('localizedBaseName') == card_query)
                champions={c.get('englishName','').partition(',')[0].casefold() for c in MIGRATED_DATA['cards']
                           if card_query.casefold() in (c.get('localizedBaseName','').casefold(),c.get('englishName','').partition(',')[0].casefold())
                           and c.get('englishName') and c.get('localizedBaseName')}
                if champions:
                    existing={x.get('title') for x in results}
                    tagged=[c for c in MIGRATED_DATA['cards'] if champions.intersection(t.casefold() for t in c.get('tags',[]))]
                    for item in tagged:
                        if len(results)>=6: break
                        if item.get('name') in existing: continue
                        matches=await asyncio.to_thread(migrated_search,'card',card_name=item.get('publicCode',''),limit=1)
                        if matches and matches[0].get('title') not in existing:
                            results.append(matches[0]); existing.add(matches[0].get('title'))
                normalized=normalize_card_query(card_query)
                if not results and normalized and normalized!=card_query:
                    results=await asyncio.to_thread(migrated_search,'card',card_name=normalized,limit=6)
                if not results and re.search(r'[㐀-鿿]', card_query) and re.search(r'[A-Za-z]', card_query):
                    terms=re.findall(r'[A-Za-z]+|[㐀-鿿]+',card_query.casefold())
                    matches=[c for c in MIGRATED_DATA['cards'] if all(term in (c.get('name','')+' '+c.get('englishName','')).casefold() for term in terms)]
                    for match in matches[:6]:
                        results.extend(await asyncio.to_thread(migrated_search,'card',card_name=match.get('publicCode',''),limit=1))
                homophone_note=''
                if len(results)==1 and '同音错字候选' in results[0].get('text',''):
                    # Only one card sounds like the query: show it instead of asking.
                    results=[{**results[0],'text':results[0]['text'].partition('\n')[2]}]
                    homophone_note=f"没有找到「{card_query}」，已按同音卡名查询。\n"
                if len(results)>1:
                    candidate_results=results
                    self.pending[choice_key]={'expires':time.monotonic()+120,'results':results,'question':card_query,'language':language}
                    prompt=' @我 并回复编号' if typ.startswith('GROUP') else '回复编号'
                    is_homophone=any('同音错字候选' in x.get('text','') for x in results)
                    prefix='没有找到匹配卡牌，可能是同音错字，请确认：\n' if is_homophone else '找到多个候选，请在两分钟内'+prompt+'：\n'
                    result=prefix+'\n'.join(f"{i+1}. {card_candidate_label(x)}" for i,x in enumerate(results)); image=None
                elif results:
                    self.card_history[history_key]={'card':results[0],'expires':now+120}
                    x=await enrich_card(results[0],language)
                    if homophone_note: x={**x,'text':homophone_note+x.get('text','')}
                    result=f"{card_heading(x)}\n{x.get('text','')}\n来源：{x.get('source_url','')}"; image=x.get('image_url')
                    if image: card_result=x
                    else: card_without_image=True
                else: result='没有找到卡牌，请尝试英文卡名或编号。'; image=None
            elif content.startswith('搜索 ') and not meaningful_search_query(content[3:]):
                result='没有找到匹配资料。请使用“搜索 关键词”或“搜索 规则编号”。'; image=None
            elif content.startswith('搜索 '):
                q=content[3:].strip()
                direct_rule_result=None
                if re.match(r'(?i)^FAQ\s+',q):
                    kind='faq'; q=re.sub(r'(?i)^FAQ\s+','',q)
                    results=[x for x in await asyncio.to_thread(migrated_search,'faq',query=q,limit=6) if x.get('kind')=='FAQ' and x.get('title')]
                elif re.match(r'(?i)^勘误\s+',q):
                    kind='errata'; q=re.sub(r'(?i)^勘误\s+','',q)
                    results=[x for x in await asyncio.to_thread(migrated_search,'errata',query=q,limit=6) if x.get('kind')=='Errata' and x.get('title')]
                else:
                    kind='tournament_rule' if '赛事规则' in q else 'rule'
                    direct_number=re.fullmatch(r'\d{3}(?:\.[a-z0-9]+)*',q,re.I)
                    mapped_numbers=list(dict.fromkeys(term for term in ([q] if direct_number else expand_glossary(q))
                                                      if re.fullmatch(r'\d{3}(?:\.[a-z0-9]+)*',term,re.I)))
                    results=[]
                    related=[]
                    for number in mapped_numbers:
                        matches=await asyncio.to_thread(migrated_search,kind,rule_number=number,limit=100)
                        direct_pattern=re.compile(re.escape(number)+r'\.[a-z]',re.I)
                        results.extend(item for item in matches if str(item.get('code','')).casefold()==number.casefold())
                        results.extend(item for item in matches if direct_pattern.fullmatch(str(item.get('code',''))))
                        related.extend(matches)
                    if mapped_numbers:
                        for parent in dict.fromkeys(number.partition('.')[0] for number in mapped_numbers if '.' in number):
                            results.extend(await asyncio.to_thread(migrated_search,kind,rule_number=parent,limit=1))
                    results.extend(related)
                    results.extend(await asyncio.to_thread(migrated_search,kind,query=q,limit=6))
                    unique=[]; seen_results=set()
                    for item in results:
                        if not item.get('title'): continue
                        identity=item.get('href') or item.get('source_url') or (item.get('kind'),item.get('code'),item.get('title'))
                        if identity not in seen_results:
                            seen_results.add(identity); unique.append(item)
                    results=unique[:6]
                    if not results:
                        for fallback_kind in ('faq','errata','site_index'):
                            results.extend(await asyncio.to_thread(migrated_search,fallback_kind,query=q,limit=3))
                    if direct_number:
                        exact=[item for item in results if str(item.get('code','')).casefold()==q.casefold()]
                        if len(exact)==1:
                            x=exact[0]
                            cited_entries=[x]
                            children=[item for item in results if re.fullmatch(re.escape(q)+r'\.[a-z]',str(item.get('code','')),re.I)]
                            cited_entries.extend(children)
                            cited_body='\n\n'.join(
                                f"[{index}] {item.get('title','资料')}\n{item.get('text','')}"
                                for index,item in enumerate(cited_entries,1))
                            direct_rule_result=CitationAnswer(cited_body,citation_records(cited_entries),ruling=False)
                            results=exact
                if direct_rule_result is not None:
                    result=direct_rule_result; image=None
                elif len(results)>1:
                    candidate_results=results
                    self.pending[choice_key]={'expires':time.monotonic()+120,'results':results,'question':q}
                    prompt=' @我 并回复编号' if typ.startswith('GROUP') else '回复编号'
                    result='找到多个资料，请在两分钟内'+prompt+'：\n'+'\n'.join(f"{i+1}. {x['title']}：{re.sub(r'\s+',' ',x.get('text',''))[:36]}" for i,x in enumerate(results)); image=None
                else:
                    x=results[0] if results else None
                    image=x.get('image_url') if x and x.get('kind')=='Card' else None
                    text=x.get('text','') if image else x.get('text','')[:1000] if x else ''
                    if image:
                        result=f"{x['title']}\n{text}\n来源：{x.get('source_url','')}"
                        card_result=x
                    elif x and x.get('kind')=='Card':
                        result=f"{x['title']}\n{text}\n来源：{x.get('source_url','')}"
                        card_without_image=True
                    elif x:
                        result=CitationAnswer(f"[1] {x.get('title','资料')}\n{text}",citation_records([x]),ruling=False)
                    else:
                        result='没有找到匹配资料。可尝试英文关键词或规则编号。'
            else:
                content, corrections=await asyncio.to_thread(correct_unique_homophones, content)
                mentions=await asyncio.to_thread(resolve_mentions, content, history=history['card'] if history else None)
                if is_followup(content):
                    followup=previous_exchanges(self.recent_context.snapshot(f'{chat_type}:{target}', limit=20), member or target)
                mentions=settle_confirmed_cards(mentions, followup)
                recognizing=asyncio.create_task(recognize_question_mentions(content, mentions,
                    history.get('card') if history else None))
                self.tasks.add(recognizing)
                recognizing.add_done_callback(self.tasks.discard)
                recognition=None
                ambiguous=[m for m in mentions if m.get('status')=='ambiguous' and m.get('candidates')]
                if ambiguous:
                    # The user has to choose anyway: ask now and let recognition finish meanwhile.
                    mentions, semantic_uncertain=ambiguous, False
                    recognition=({m['mention'] for m in ambiguous}, recognizing)
                else:
                    mentions, semantic_uncertain=await recognizing
                    mentions=settle_confirmed_cards(mentions, followup)
                mentions=[{'mention': '', 'status': 'resolved', 'candidates': [],
                           'interpretation': f"注：已将「{typo}」理解为「{card.get('name','')}」；如果不是这张，请用完整卡名重新提问。"}
                          for typo, card in corrections] + mentions
                if mentions:
                    result, candidate_results=await verify_question(content, mentions, [], uncertain=semantic_uncertain,
                                                                    recognition=recognition)
                    image=None
                else:
                    groups=await asyncio.to_thread(migrated_ambiguous_card_groups,content)
                    if groups:
                        group=groups[0]
                        candidates=group['results']
                        candidate_results=candidates
                        self.pending[choice_key]={'expires':time.monotonic()+120,'results':candidates,'question':content,
                                                  'flow':'question','group_name':group['name'],'followup':followup}
                        prompt=' @我 并回复编号' if typ.startswith('GROUP') else '回复编号'
                        typo=next((x.get('homophone_query') for x in candidates if x.get('homophone_query')),'')
                        typo_note=f'（「{typo}」可能是「{group["name"]}」，请确认）' if typo else ''
                        result=f"问题中「{group['name']}」有多个卡牌匹配{typo_note}，请在两分钟内{prompt}以继续回答：\n"+'\n'.join(
                            f"{i+1}. {card_candidate_label(x)}" for i,x in enumerate(candidates)); image=None
                    else:
                        if model_active: await announce_model_request()
                        result=await asyncio.wait_for(run_model_judge(content),timeout=max(1,240-(time.monotonic()-started)))
                        if semantic_uncertain and has_unresolved_card_position(content, mentions):
                            notice = SEMANTIC_UNCERTAINTY_NOTICE
                            result = (replace(result, body=result.body.rstrip() + '\n\n' + notice)
                                      if isinstance(result, CitationAnswer) else str(result).rstrip() + '\n\n' + notice)
                        image=None
            if help_menu:
                await self.send_help_menu(path,msgid,key,member or target,seq_offset=reply_prefix)
            elif candidate_prompt or candidate_results:
                await self.send_candidates(path,result,candidate_results or [],msgid,key,member or target,
                                           seq_offset=reply_prefix,
                                           allow_zero=candidate_allow_zero if candidate_prompt else False,
                                           page=candidate_page_number,
                                           pending=self.pending.get(choice_key))
            elif card_result:
                await self.send_card(path,card_result,result,msgid,key,member or target,seq_offset=reply_prefix)
            elif isinstance(result, CitationAnswer):
                await self.send_citation_answer(path,result,msgid,key,member or target,seq_offset=reply_prefix)
            else:
                if card_without_image:
                    LOG.info('查卡模式=split-fallback code=%s message=%s',None,'无卡图')
                    result = card_guidance({}, 'group' if typ.startswith('GROUP') else 'c2c') + '\n' + result
                await self.send_reply(path,result,msgid,key,member or target,seq_offset=reply_prefix)
            response_sent=True
            finish_event={'event':'finish','timestamp':datetime.now(timezone.utc).isoformat(),'chat_type':chat_type,'group_openid':target if typ.startswith('GROUP') else None,'user_openid':member or target,'message_id':msgid,'interaction_id':msgid,'result':'answered','processed_text':result.body if isinstance(result,CitationAnswer) else result,'processing_type':'command' if incoming_content.startswith(('查卡 ','搜索 ')) else 'question','duration_ms':int((time.monotonic()-started)*1000),'selection':selected_choice,'card_resolution':card_resolution}
            finish_event.update(model_router.failure_fields() or judge_failure)
            if __import__('riftref_core.bug_report', fromlist=['parse_bug_command']).parse_bug_command(content) is None:
                self.recent_context.record(
                    f'{chat_type}:{target}',
                    user_id=member or target,
                    processing_type=finish_event['processing_type'],
                    query=judged_question or incoming_content,
                    reply_preview=str(finish_event['processed_text'] or ''),
                    # Only rulings can serve as context for a follow-up.
                    result='answered' if ruled else 'replied',
                    duration_ms=finish_event['duration_ms'],
                )
            await asyncio.to_thread(self.interactions.append, finish_event)
        except Exception as error:
            timed_out=isinstance(error, asyncio.TimeoutError)
            label='timeout' if timed_out else type(error).__name__
            fallback_sent=False
            if not response_sent:
                try:
                    sent_sequences=self.sent_parts.get(key,set())
                    offset=max(reply_prefix,max(sent_sequences,default=0),self.card_attempted.get(key,0))
                    fallback_text='处理超时，请稍后重试。' if timed_out else '暂时无法处理这个问题，请稍后重试。'
                    await self.send_reply(path,fallback_text,msgid,key,member or target,seq_offset=offset)
                    fallback_sent=True
                except Exception:
                    LOG.warning('降级回复发送失败 (%s)',type(error).__name__)
            if not fallback_sent and not self.sent_parts.get(key):
                self.seen.pop(key,None)
            self.status(last_error=label)
            await asyncio.to_thread(self.interactions.append, {'event':'finish','timestamp':datetime.now(timezone.utc).isoformat(),'chat_type':chat_type,'group_openid':target if typ.startswith('GROUP') else None,'user_openid':member or target,'message_id':msgid,'result':label,'processed_text':'处理超时，请稍后重试。' if timed_out else '', 'processing_type':'timeout' if timed_out else 'error','duration_ms':int((time.monotonic()-started)*1000)})
            LOG.warning('发送回复失败 (%s)',label)

    async def heartbeat(self, ws, interval):
        while True:
            await asyncio.sleep(interval)
            await ws.send_json({'op': 1, 'd': self.seq})

    async def connection(self):
        gateway = await self.request('GET', '/gateway')
        gateway_url = gateway.get('url') if isinstance(gateway, dict) else None
        if not isinstance(gateway_url, str) or not gateway_url:
            raise RuntimeError('GET /gateway 响应缺少有效 url')
        async with self.session.ws_connect(gateway_url, heartbeat=None) as ws:
            hello = await ws.receive_json(timeout=20)
            if hello.get('op') != 10:
                raise RuntimeError('网关未发送 Hello')
            token = 'QQBot ' + await self.access_token()
            if self.session_id and self.seq is not None:
                await ws.send_json({'op': 6, 'd': {'token': token, 'session_id': self.session_id, 'seq': self.seq}})
            else:
                await ws.send_json({'op': 2, 'd': {'token': token, 'intents': self.intents, 'shard': [0, 1]}})
            hb = asyncio.create_task(self.heartbeat(ws, hello['d']['heartbeat_interval'] / 1000))
            try:
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    event = msg.json()
                    self.status(last_event_at=datetime.now(timezone.utc).isoformat())
                    if event.get('s') is not None:
                        self.seq = event['s']
                    op = event.get('op')
                    if op == 0:
                        if event.get('t') == 'READY':
                            self.session_id = event['d']['session_id']
                            self.status(connected=True, ready_at=datetime.now(timezone.utc).isoformat())
                            LOG.info('QQ 网关已连接 intents=%s',self.intents)
                        elif event.get('t') == 'RESUMED':
                            self.status(connected=True)
                        task = asyncio.create_task(self.dispatch(event))
                        self.tasks.add(task)
                        task.add_done_callback(self.tasks.discard)
                    elif op == 1:
                        await ws.send_json({'op': 1, 'd': self.seq})
                    elif op == 7:
                        break
                    elif op == 9:
                        self.session_id, self.seq = None, None
                        break
            finally:
                hb.cancel()
                await asyncio.gather(hb, return_exceptions=True)
                self.status(connected=False)
            if ws.close_code in (4006, 4007) or ws.close_code and 4900 <= ws.close_code <= 4913:
                self.session_id, self.seq = None, None
            if ws.close_code in (4013,4014) and self.intents & (1 << 26):
                self.intents = 1 << 25
                self.session_id, self.seq = None, None
                LOG.warning('QQ 互动 intents 被拒绝，回退 intents=%s',self.intents)
                return
            if ws.close_code in (4001, 4002, 4010, 4011, 4012, 4013, 4014, 4914, 4915):
                self.status(last_error='GatewayClose', last_error_code=ws.close_code)
                LOG.error('QQ 网关拒绝连接，错误码 %s', ws.close_code)
                raise FatalGatewayError('QQ 网关拒绝连接')

    async def check(self):
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as self.session:
            await self.access_token()
            gateway = await self.request('GET', '/gateway')
            gateway_url = gateway.get('url') if isinstance(gateway, dict) else None
            parsed_gateway = urlsplit(gateway_url) if isinstance(gateway_url, str) else None
            if (not parsed_gateway or parsed_gateway.scheme != 'wss' or not parsed_gateway.hostname
                    or parsed_gateway.username or parsed_gateway.password):
                raise RuntimeError('GET /gateway 响应缺少有效 wss url')
        self.status(check_ok=True)

    async def refresh_token_loop(self):
        while True:
            await asyncio.sleep(30)
            if self.token and time.monotonic() >= self.expires - 60:
                try:
                    await self.access_token(force=True)
                except Exception as error:
                    self.log_card_pipeline_error('token-refresh', error)

    async def _start_judge_bridge(self):
        port_raw = os.getenv('JUDGE_BRIDGE_PORT', '8092').strip()
        if not port_raw or port_raw == '0':
            return None
        from aiohttp import web

        async def handle_health(_request):
            return web.json_response({'status': 'ok'})

        async def handle_judge(request):
            try:
                body = await request.json()
            except Exception:
                return web.json_response({'error': 'invalid json'}, status=400)
            question = str(body.get('question') or '').strip()
            if not question:
                return web.json_response({'error': 'empty question'}, status=400)
            await asyncio.to_thread(self.maybe_reload_data)
            model_router = ModelRouter(
                self.credentials.get('LLM_MODEL', ''),
                self.credentials.get('LLM_FALLBACK_MODELS', ''),
                reasoning_effort=self.credentials.get('LLM_REASONING_EFFORT') or None,
                reasoning_effort_policies=self.credentials.get('LLM_REASONING_EFFORT_POLICIES') or None,
            )
            try:
                import card_mentions as _cm
                def _prepare_bridge():
                    resolved_names = []
                    for _m in _cm.resolve_mentions(question):
                        for _c in (_m.get('candidates') or [])[:2]:
                            _n = _c.get('title') or _c.get('name') or ''
                            if _n and _n not in resolved_names:
                                resolved_names.append(_n)
                    search_query = question + (' ' + ' '.join(resolved_names) if resolved_names else '')
                    return retrieve_multi_source_evidence(
                        search_query,
                        total_limit=INITIAL_EVIDENCE_LIMIT,
                        search_tool=migrated_search,
                    )
                evidence = await asyncio.to_thread(_prepare_bridge)
                judge = Judge(
                    self.entries,
                    self.session,
                    self.credentials.get('LLM_BASE_URL', ''),
                    self.credentials.get('LLM_API_KEY', ''),
                    self.credentials.get('LLM_MODEL', ''),
                    search_tool=migrated_search,
                    router=model_router,
                )
                async with self.model_gate:
                    ans = await asyncio.wait_for(
                        judge.reply(question, initial_evidence=evidence),
                        timeout=220,
                    )
                if ans is None:
                    return web.json_response({'error': 'empty answer'}, status=502)
                if hasattr(ans, 'body'):
                    from riftref_core.format_utils import format_ruling_answer
                    sources = getattr(ans, 'references', None) or getattr(ans, 'sources', None) or []
                    text = format_ruling_answer(ans.body, sources, max_sources=4, include_sources=True)
                else:
                    text = str(ans)
                return web.json_response({
                    'text': text,
                    'type': type(ans).__name__,
                    'effort': model_router.reasoning_effort_for(model_router.current_model, 'reply'),
                })
            except asyncio.TimeoutError:
                LOG.warning('judge bridge 超时 (220s)')
                return web.json_response({'error': 'timeout'}, status=504)
            except Exception as error:
                LOG.warning('judge bridge 异常: %s', type(error).__name__)
                return web.json_response({'error': type(error).__name__}, status=502)

        app = web.Application()
        app.router.add_get('/v1/health', handle_health)
        app.router.add_post('/v1/judge', handle_judge)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', int(port_raw))
        await site.start()
        LOG.info('本地 Judge 桥接已启动: http://127.0.0.1:%s/v1/judge', port_raw)
        return runner

    async def run(self):
        timeout = aiohttp.ClientTimeout(total=30)
        failures = 0
        async with aiohttp.ClientSession(timeout=timeout) as self.session:
            token_refresh_task = asyncio.create_task(self.refresh_token_loop())
            judge_bridge_runner = None
            try:
                judge_bridge_runner = await self._start_judge_bridge()
            except Exception as error:
                LOG.warning('本地 Judge 桥接启动失败: %s', type(error).__name__)
            try:
                while True:
                    started = time.monotonic()
                    retry_after = 0
                    try:
                        await self.connection()
                        if time.monotonic() - started >= 60:
                            failures = 0
                    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, RuntimeError) as error:
                        label = type(error).__name__
                        self.status(connected=False, last_error=label)
                        if isinstance(error, QQError) and 400 <= error.status < 500 and error.status != 429:
                            LOG.error('网关或鉴权请求失败，停止运行 (HTTP %s code=%s)', error.status, error.code)
                            raise
                        LOG.warning('网关连接失败，将重试 (%s)', label)
                        if isinstance(error, QQError):
                            retry_after = error.retry_after
                    await asyncio.sleep(backoff(failures, retry_after))
                    failures += 1
            finally:
                if judge_bridge_runner is not None:
                    await judge_bridge_runner.cleanup()
                token_refresh_task.cancel()
                await asyncio.gather(token_refresh_task, return_exceptions=True)
                self.status(connected=False)
                if self.tasks:
                    await asyncio.gather(*self.tasks, return_exceptions=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='RiftRef QQ 官方机器人')
    parser.add_argument('--check', action='store_true', help='只检查凭据、token 与网关发现，不连接 WebSocket 或发消息')
    parser.add_argument('--health', action='store_true', help='本地状态与数据健康检查，不连接网络')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.CRITICAL if args.check or args.health else logging.INFO)
    LOG.info(data_source_log_line(MIGRATED_DATA_SOURCE))
    if args.health:
        try:
            state_path=Path(os.getenv('RIFTREF_STATUS_FILE',str(STATE_FILE)))
            state=json.loads(state_path.read_text(encoding='utf8')) if state_path.exists() else {}
            print(json.dumps({'healthy':bool(MIGRATED_DATA['items'] and MIGRATED_DATA['cards'] and load_sources(os.getenv('RIFTREF_SOURCES',os.path.join(os.path.dirname(__file__),'data','sources.json')))), 'data_source':MIGRATED_DATA_SOURCE['kind'],'data_revision':MIGRATED_DATA_SOURCE['revision'],'connected':state.get('connected',False),'ready_at':state.get('ready_at'),'last_error_code':state.get('last_error_code')},ensure_ascii=False))
            return 0
        except Exception:
            print('{"healthy":false}')
            return 1
    bot = None
    try:
        try:
            credentials = load_credentials()
            model_config = load_model_config()
            reasoning_effort, reasoning_policies = normalize_reasoning_config(model_config)
            model_config['LLM_REASONING_EFFORT'] = reasoning_effort or ''
            model_config['LLM_REASONING_EFFORT_POLICIES'] = reasoning_policies
            credentials.update(model_config)
        except ValueError as error:
            raise FatalConfigurationError('配置文件无效或无法访问') from error
        appid, secret = credentials.get('QQ_APP_ID'), credentials.get('QQ_CLIENT_SECRET')
        if not appid or not secret:
            raise FatalConfigurationError('缺少 QQ 凭据')
        if model_config.get('LLM_BASE_URL') and model_config.get('LLM_MODEL'):
            host=urlsplit(model_config['LLM_BASE_URL']).hostname or ''
            loopback=host.casefold()=='localhost' or host=='::1' or host.startswith('127.')
            primary_model = model_config['LLM_MODEL']
            LOG.info('模型已配置: %s @ %s', primary_model, '回环' if loopback else host)
            fallback_config = resolve_fallback_config(model_config)
            model_chain = (primary_model, *normalize_fallback_models(primary_model, fallback_config))
            chain_text = ' → '.join(model_chain)
            LOG.info('模型链: %s', chain_text)
            effort_router = ModelRouter(primary_model, fallback_models=model_chain[1:],
                                        reasoning_effort=model_config.get('LLM_REASONING_EFFORT'),
                                        reasoning_effort_policies=model_config.get(
                                            'LLM_REASONING_EFFORT_POLICIES'))
            effort_text = effort_router.reasoning_summary()
            LOG.info('推理等级: %s', effort_text)
            if args.check:
                print('模型链：' + chain_text)
                print('推理等级：' + effort_text)
        path = os.getenv('RIFTREF_SOURCES', os.path.join(os.path.dirname(__file__), 'data', 'sources.json'))
        api = 'https://sandbox.api.sgroup.qq.com' if os.getenv('QQ_SANDBOX', '').lower() in ('1', 'true', 'yes') else API
        bot = Bot(appid, secret, load_sources(path), credentials=credentials,
                  state_file=os.getenv('RIFTREF_STATUS_FILE', str(STATE_FILE)), api=api)
        asyncio.run(bot.check() if args.check else bot.run())
    except KeyboardInterrupt:
        return
    except Exception as error:
        if bot:
            bot.status(check_ok=False, last_error=type(error).__name__)
        fatal = isinstance(error, (FatalConfigurationError, FatalGatewayError)) or (isinstance(error, QQError) and 400 <= error.status < 500 and error.status != 429)
        if args.check:
            code = error.code if isinstance(error, QQError) and error.code is not None else error.status if isinstance(error, QQError) else type(error).__name__
            print(f'QQ 检查失败：错误码 {code}')
        else:
            LOG.error('QQ 运行失败 (%s)；请检查配置、权限和网络', type(error).__name__)
        raise SystemExit(78 if fatal else 1) from None
    if args.check:
        print('QQ 检查成功')


if __name__ == '__main__':
    main()
