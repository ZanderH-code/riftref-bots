"""Load the five RiftRef snapshot files from either built-in or external data.

The external directory is opt-in through ``RIFTREF_DATA_DIR``.  All five files
are validated as one group; any problem falls back to the built-in copy and is
reported once through the module logger.  Results are cached per process, so a
running bot changes data only after a restart.
"""
import json
import logging
import os
from pathlib import Path

import dataset_build

LOG = logging.getLogger('riftref')
ROOT = Path(__file__).resolve().parent
MAX_FILE_BYTES = 64 * 1024 * 1024

# Logical key -> file name inside the data directory.
FILES = {
    'cards': 'cards-catalog.json',
    'cards_zh': 'cards-catalog.zh-CN.json',
    'site_en': 'site-search.en.json',
    'site_zh': 'site-search.zh-CN.json',
    'rule_editions': 'rule-editions.json',
}

_CACHE = {}


def _read_json(path):
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError('file too large')
    return json.loads(path.read_text(encoding='utf-8'))


def _load_builtin(root):
    directory = (Path(root).resolve() / 'data').resolve()
    parsed = {}
    try:
        for key, file_name in FILES.items():
            parsed[key] = _read_json(directory / file_name)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError('RiftRef 迁移资料缺失或无效') from error
    return parsed, directory


def _lookup(dataset, key):
    if not isinstance(dataset, dict):
        return None
    if key in dataset:
        return dataset[key]
    if FILES[key] in dataset:
        return dataset[FILES[key]]
    files = dataset.get('files')
    if isinstance(files, dict):
        return files.get(FILES[key])
    return None


def _card_count(dataset, key):
    value = _lookup(dataset, key)
    cards = value.get('cards') if isinstance(value, dict) else None
    return len(cards) if isinstance(cards, list) else 0


def _item_count(dataset, key):
    value = _lookup(dataset, key)
    items = value.get('items') if isinstance(value, dict) else None
    return len(items) if isinstance(items, list) else 0


def validate_dataset(dataset, baseline=None):
    """Return validation reasons for a parsed group of five files.

    ``baseline`` is the built-in group used for the 50% count floor.  When it
    is omitted, only structural checks run.  Reasons are safe to log: they
    contain file names, positions and expected shapes, never card text.
    """
    reasons = []

    def section(key):
        return _lookup(dataset, key)

    def cards_check(key, localized=False):
        file_name = FILES[key]
        value = section(key)
        if not isinstance(value, dict):
            reasons.append(f'{file_name}: 顶层不是对象')
            return
        cards = value.get('cards')
        if not isinstance(cards, list) or not cards:
            reasons.append(f'{file_name}: cards 不是非空列表')
            return
        for index, card in enumerate(cards):
            if not isinstance(card, dict):
                reasons.append(f'{file_name}: cards[{index}] 不是对象')
                return
            card_id = card.get('id')
            if not isinstance(card_id, str) or not card_id.strip():
                reasons.append(f'{file_name}: cards[{index}] id 不是非空字符串')
                return
            if not any(character.isdigit() for character in card_id):
                reasons.append(f'{file_name}: cards[{index}] id 不含数字')
                return
            if not isinstance(card.get('name'), str) or not card['name'].strip():
                reasons.append(f'{file_name}: cards[{index}] name 不是非空字符串')
                return
            for field in ('localizedBaseName', 'englishName', 'publicCode'):
                if field in card and not isinstance(card[field], str):
                    reasons.append(f'{file_name}: cards[{index}] {field} 不是字符串')
                    return
            if 'tags' not in card or not isinstance(card['tags'], list) or not all(
                    isinstance(tag, str) for tag in card['tags']):
                reasons.append(f'{file_name}: cards[{index}] tags 不是字符串列表')
                return
            if localized and not (card.get('localizedBaseName') or card.get('name')):
                reasons.append(f'{file_name}: cards[{index}] 缺少 localizedBaseName 或 name')
                return

    def site_check(key):
        file_name = FILES[key]
        value = section(key)
        if not isinstance(value, dict):
            reasons.append(f'{file_name}: 顶层不是对象')
            return
        items = value.get('items')
        if not isinstance(items, list) or not items:
            reasons.append(f'{file_name}: items 不是非空列表')
            return
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                reasons.append(f'{file_name}: items[{index}] 不是对象')
                return
            if not isinstance(item.get('kind'), str) or not item['kind'].strip():
                reasons.append(f'{file_name}: items[{index}] kind 不是非空字符串')
                return
            if not isinstance(item.get('href'), str) or not item['href'].strip():
                reasons.append(f'{file_name}: items[{index}] href 不是非空字符串')
                return
            for field in ('text', 'title', 'parentTitle', 'code', 'summary'):
                if field in item and not (isinstance(item[field], str) or item[field] is None):
                    reasons.append(f'{file_name}: items[{index}] {field} 不是字符串或 null')
                    return

    cards_check('cards')
    cards_check('cards_zh', localized=True)
    site_check('site_en')
    site_check('site_zh')
    editions = section('rule_editions')
    if not isinstance(editions, dict):
        reasons.append(f'{FILES["rule_editions"]}: 顶层不是对象')
    else:
        for language in ('en', 'zh-CN'):
            group = editions.get(language)
            if not isinstance(group, dict):
                reasons.append(f'{FILES["rule_editions"]}: 缺少 {language} 对象')
                continue
            for version, entry in group.items():
                if not isinstance(entry, dict):
                    reasons.append(
                        f'{FILES["rule_editions"]}: {language}.{version} 不是对象')
                    break
                if 'supersedes' in entry and not (
                        isinstance(entry['supersedes'], str) or entry['supersedes'] is None):
                    reasons.append(
                        f'{FILES["rule_editions"]}: {language}.{version}.supersedes 不是字符串或 null')
                    break

    if baseline is not None:
        for key in ('cards', 'cards_zh'):
            builtin = _card_count(baseline, key)
            external = _card_count(dataset, key)
            if builtin and external * 2 < builtin:
                reasons.append(
                    f'{FILES[key]}: cards 数量 {external} 低于内置 {builtin} 的 50%')
        for key in ('site_en', 'site_zh'):
            builtin = _item_count(baseline, key)
            external = _item_count(dataset, key)
            if builtin and external * 2 < builtin:
                reasons.append(
                    f'{FILES[key]}: items 数量 {external} 低于内置 {builtin} 的 50%')
    return reasons


def _trial_build(dataset, builtin_dir):
    try:
        dataset_build.build_search_data(dataset)
    except Exception as error:
        return ('构建失败(搜索数据, cards-catalog.zh-CN.json/cards-catalog.json/'
                f'site-search.zh-CN.json/site-search.en.json/rule-editions.json): '
                f'{type(error).__name__}')
    try:
        glossary = json.loads((builtin_dir / 'glossary.json').read_text(encoding='utf-8'))
        dataset_build.build_card_indexes(dataset, glossary)
    except Exception as error:
        return ('构建失败(卡牌索引, cards-catalog.zh-CN.json/site-search.zh-CN.json): '
                f'{type(error).__name__}')
    return None


def _load_external(directory, baseline, builtin_dir):
    parsed = {}
    reasons = []
    for key, file_name in FILES.items():
        path = directory / file_name
        try:
            if not path.is_file():
                reasons.append(f'{file_name}: 文件不存在')
                continue
            parsed[key] = _read_json(path)
        except (ValueError, RecursionError):
            reasons.append(f'{file_name}: 超过 64 MB 或 JSON 无法解析')
        except OSError:
            reasons.append(f'{file_name}: 无法读取')
    if len(parsed) == len(FILES):
        reasons.extend(validate_dataset(parsed, baseline))
        if not reasons:
            build_reason = _trial_build(parsed, builtin_dir)
            if build_reason:
                reasons.append(build_reason)
    return parsed, reasons


def load_dataset(root=None):
    """Return the five parsed files plus source metadata.

    The first call for a root fixes the result for the rest of the process.
    ``RIFTREF_DATA_DIR`` is resolved (following symlinks) before any file is
    read, so the five files can only come from one revision.
    """
    base = Path(root if root is not None else ROOT).resolve()
    cache_key = str(base)
    cached = _CACHE.get(cache_key)
    if cached is not None:
        return cached

    builtin, builtin_dir = _load_builtin(base)
    requested = os.environ.get('RIFTREF_DATA_DIR', '').strip()
    if not requested:
        result = {
            **builtin,
            'files': builtin,
            'source': {
                'kind': 'builtin',
                'path': str(builtin_dir),
                'revision': builtin_dir.name,
                'fallback_reason': None,
            },
        }
        _CACHE[cache_key] = result
        return result

    try:
        directory = Path(requested).resolve(strict=True)
        if not directory.is_dir():
            raise NotADirectoryError(requested)
    except (OSError, RuntimeError) as error:
        reasons = [f'外部目录不可用: {requested}']
    else:
        parsed, reasons = _load_external(directory, builtin, builtin_dir)
        if not reasons:
            result = {
                **parsed,
                'files': parsed,
                'source': {
                    'kind': 'external',
                    'path': str(directory),
                    'revision': directory.name,
                    'fallback_reason': None,
                },
            }
            _CACHE[cache_key] = result
            return result
        reasons = [f'{requested}（解析为 {directory}）: {reason}' for reason in reasons]

    reason = '; '.join(reasons)
    LOG.warning('资料来源回退 builtin: %s', reason)
    result = {
        **builtin,
        'files': builtin,
        'source': {
            'kind': 'builtin',
            'path': str(builtin_dir),
            'revision': builtin_dir.name,
            'fallback_reason': reason,
        },
    }
    _CACHE[cache_key] = result
    return result


def reload_if_changed(root=None):
    """Hot-reload external dataset when RIFTREF_DATA_DIR resolves to a new path.

    Returns ``(reloaded: bool, dataset: dict)``.  On any validation/build error,
    the previously loaded dataset is kept intact and ``(False, current)`` is
    returned.
    """
    base = Path(root if root is not None else ROOT).resolve()
    cache_key = str(base)
    current = _CACHE.get(cache_key)
    if current is None:
        return False, load_dataset(base)

    requested = os.environ.get('RIFTREF_DATA_DIR', '').strip()
    if not requested:
        return False, current

    try:
        target = Path(requested).resolve(strict=True)
        if not target.is_dir():
            return False, current
    except (OSError, RuntimeError):
        return False, current

    if str(target) == current.get('source', {}).get('path'):
        return False, current

    builtin, builtin_dir = _load_builtin(base)
    parsed, reasons = _load_external(target, builtin, builtin_dir)
    if reasons:
        LOG.warning('资料热重载校验失败，保持当前版本 (%s): %s',
                    current.get('source', {}).get('revision'), '; '.join(reasons))
        return False, current

    result = {
        **parsed,
        'files': parsed,
        'source': {
            'kind': 'external',
            'path': str(target),
            'revision': target.name,
            'fallback_reason': None,
        },
    }
    _CACHE[cache_key] = result
    LOG.info('资料已热重载: external revision=%s', target.name)
    return True, result
