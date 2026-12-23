"""Resolve card references using only the supplied or local card catalog.

resolve_mentions(text, cards=None, history=None) returns mentions in text order.
``cards`` may be a catalog list or a mapping containing ``cards``. ``history``
may be a previously selected card item (or a list of such items).
"""
import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path

import datafiles
import dataset_build

_ROOT = Path(__file__).resolve().parent
_ALIASES = json.loads((_ROOT / 'data' / 'card-aliases.json').read_text(encoding='utf-8'))
_DATASET = datafiles.load_dataset()
DATA_SOURCE = _DATASET['source']
_GLOSSARY = json.loads((_ROOT / 'data' / 'glossary.json').read_text(encoding='utf-8'))
_BUILT = dataset_build.build_card_indexes(_DATASET, _GLOSSARY)
_DEFAULT_CARDS = _BUILT['cards']
_RULE_WORDS = _BUILT['rule_words']
_RULE_TEXTS = _BUILT['rule_texts']
_NAME_LENGTHS = _BUILT['name_lengths']
_DEFAULT_ALIAS_INDEX = None
_DEFAULT_MATCH_INDEX = None
_DEFAULT_PARTIAL_INDEX = None
_DEFAULT_HOMOPHONE_INDEX = None


def reload_if_changed():
    """Rebuild card mention indexes when datafiles has loaded a new revision."""
    global _DATASET, DATA_SOURCE, _BUILT, _DEFAULT_CARDS, _RULE_WORDS, _RULE_TEXTS
    global _NAME_LENGTHS, _DEFAULT_ALIAS_INDEX, _DEFAULT_MATCH_INDEX, _DEFAULT_PARTIAL_INDEX
    global _DEFAULT_HOMOPHONE_INDEX
    latest = datafiles.load_dataset()
    if latest is _DATASET:
        return False
    built = dataset_build.build_card_indexes(latest, _GLOSSARY)
    _DATASET = latest
    DATA_SOURCE = latest['source']
    _BUILT = built
    _DEFAULT_CARDS = built['cards']
    _RULE_WORDS = built['rule_words']
    _RULE_TEXTS = built['rule_texts']
    _NAME_LENGTHS = built['name_lengths']
    global _MIN_NAME_LEN, _MAX_NAME_LEN
    _MIN_NAME_LEN = min(_NAME_LENGTHS) if _NAME_LENGTHS else 0
    _MAX_NAME_LEN = max(_NAME_LENGTHS) if _NAME_LENGTHS else 0
    _DEFAULT_ALIAS_INDEX = None
    _DEFAULT_MATCH_INDEX = None
    _DEFAULT_PARTIAL_INDEX = None
    _DEFAULT_HOMOPHONE_INDEX = None
    looks_like_unknown_card_name.cache_clear()
    return True
_MIN_NAME_LEN = min(_NAME_LENGTHS) if _NAME_LENGTHS else 0
_MAX_NAME_LEN = max(_NAME_LENGTHS) if _NAME_LENGTHS else 0
_QUANTITY = re.compile(r'(?:第)?[零〇一二两三四五六七八九十百千万几数\d]+(?:个|张|名|件|次|回合|阶段|处|张卡|张牌)')
_FUNCTIONAL = re.compile(r'能否|是否|可以|可否|不能|还能|再|之后|之前|以后|以前|之时|期间|的时候|然后|如果|如何|怎样|什么|多少|吗|呢|(?:后|前|时|中)$')
_UNKNOWN_LEAD_RE = re.compile(r'^(?:在|于|从|向|往|零|〇|一|二|两|三|四|五|六|七|八|九|十|百|千|万|几|数|\d|张|名|件|个)')
_SUBJECT_PATTERNS = (
    re.compile(r'(?:我方|敌方|对方)(?:的)?(?P<name>[一-鿿]{1,12}?)'
               r'(?=在场|在战场|站在战场|位于战场|被移动|被召唤)'),
    re.compile(r'(?:^|[，。！？,;；]\s*)(?P<name>[一-鿿]{1,12}?)'
               r'(?=在场|在战场|站在战场|位于战场|被移动|被召唤)'),
)
_CLAUSE_ACTION_RE = re.compile(r'(?:打出|使用|召唤|移动|结算|触发)')
_CLAUSE_PATTERN = re.compile(r'(?:^|[，,；;])\s*(?P<name>[一-鿿]{2,8}?)'
                             r'(?=能不能|能否|可否|是否|是不是|会不会|怎么|如何)')
_LEGEND_SUFFIX_RE = re.compile(r'\s*(?:的\s*)?(?:传奇头|传奇牌|传奇|头)(?!疼|痛|晕|发|部|颅|脑|绪)')
_COLOR_PREFIX_RE = re.compile(r'[红蓝绿橙黄紫](?:色)?$')
_PARTIAL_CJK_START_RE = re.compile(r'[一-鿿]')
_PARTIAL_SUFFIX_OK_RE = re.compile(r'(?:的|吗|呢|了|和|与|及|能|可|会|后|前|时|同时|在场|站在|位于|已经|被|打出|效果|技能|如何|怎么|是什么|有)')
_PARTIAL_SUBJ_PREFIX_RE = re.compile(r'\s*(?:我方|敌方|对方)(?:的)?\s*')
_PARTIAL_PRED_RE = re.compile(r'(?:在场|在战场|站在战场|位于战场|的(?:效果|技能|费用))')
_PARTIAL_UNRESOLVED_PRED_RE = re.compile(r'(?:在场|在战场|站在战场|位于战场|的)')
_PARTIAL_ACTION_END_RE = re.compile(r'(?:移动|打出|召唤|使用|选择|指定)\s*$')
_PARTIAL_COORD_PRE_RE = re.compile(r'[、和与及]$')
_PARTIAL_COORD_POST_RE = re.compile(r'[、和与及]')
_PARTIAL_ALREADY_RE = re.compile(r'已经(?:被|在场|在战场)')
_PARTIAL_CLAUSE_PRE_RE = re.compile(r'[，,、;；]\s*$')
_PARTIAL_CLAUSE_Q_RE = re.compile(r'(?:能|可|会|是否|是不是|怎么|如何|吗|呢)')


@lru_cache(maxsize=4096)
def looks_like_unknown_card_name(phrase):
    """Conservative shape check for an unverified, candidate-free rules span."""
    if not isinstance(phrase, str):
        return False
    phrase = phrase.strip()
    if (not phrase or not _MIN_NAME_LEN <= len(phrase) <= _MAX_NAME_LEN
            or phrase in _RULE_WORDS or _QUANTITY.search(phrase)
            or _UNKNOWN_LEAD_RE.match(phrase)
            or _FUNCTIONAL.search(phrase)):
        return False
    return sum(phrase in text for text in _RULE_TEXTS) < 6
_CONTEXT = re.compile(r'(?:查卡|查一下|卡牌|卡名|名为|叫做|使用|打出|选择|指定|目标是|召唤|的卡|这张卡|那张卡)')
_PRONOUN = re.compile(r'刚才那张(?:卡(?:牌)?)?|这张卡(?:牌)?|那张卡(?:牌)?|该卡(?:牌)?|它|这张|那张')
# Capture noun phrases only at recognizable card positions.
_PATTERNS = [
    re.compile(r'[【「『‘\']([^】」』’\']{2,16})[】」』’\']'),
    re.compile(r'(?:我方|敌方|对方)(?:的)?([一-鿿]{2,12}?)(?=的|在场|在战场|打出|被|与|和|，|。|？|\?)'),
    re.compile(r'(?:查卡|查一下|卡名(?:是|叫)?|名为|叫做|打出|使用|召唤|指定|选择)(?:了|一张|一名|这张|那张|的|：|:|\s)*(?!之后|之前|之时|之中|以后|以前|期间|后|时)([一-鿿]{2,8}?)(?=的时候|之后|之前|之时|之中|以后|以前|期间|的|时|后|能|可|会|和|与|跟|，|。|？|\?|\s|$)'),
    re.compile(r'(?:将|把)(?:对方的|我方的|敌方的|我的|你的|一张|一名)*([一-鿿]{2,8}?)(?=打入|放入|移动到|的|被|移|放|置|消灭|返回|变成|横置|休眠|，|。|？|\?|$)'),
    re.compile(r'([一-鿿]{2,8}?)(?=的(?:效果|技能|费用|能力|卡面|文本|减费))')
]


def _normalize_surface(value):
    normalized, positions = [], []
    for index, char in enumerate(value):
        if char.isspace() or unicodedata.category(char).startswith('P'):
            continue
        for folded in char.casefold():
            normalized.append(folded)
            positions.append(index)
    return ''.join(normalized), positions


def is_strong_card_position(text, phrase):
    """Whether a span occurs in explicit card syntax or an unqualified card action."""
    if not isinstance(text, str) or not isinstance(phrase, str) or not phrase:
        return False
    for match in re.finditer(re.escape(phrase), text):
        start, end = match.span()
        prefix, suffix = text[:start], text[end:]
        if any(left + phrase + right in text for left, right in
               (('【', '】'), ('「', '」'), ('『', '』'), ('“', '”'),
                ('「', '」'), ('‘', '’'), ('\"', '\"'), ("'", "'"))):
            return True
        if re.search(r'(?:查卡|查一下)\s*$', prefix):
            return True
        if re.match(r'(?:这张卡|那张卡|这张牌|那张牌|卡)(?:面|牌面)?', suffix):
            return True
        if re.match(r'的(?:效果|技能|能力|卡面|文本)', suffix):
            return True
        if re.search(r'(?:打出|召唤|使用)\s*$', prefix):
            return True
        if (re.search(r'(?:将|把)(?:(?:对方|我方|敌方)的|一张|一名|一个|另一个|这张|那张)*\s*$', prefix)
                and re.match(r'(?:打入|放入|移动到|移走|放置|消灭|返回|横置|休眠|被)', suffix)):
            return True
        if (re.search(r'(?:我方|敌方|对方)(?:的)?\s*$', prefix)
                and re.match(r'(?:在场|在战场|打出|被)', suffix)):
            return True
    return False


def _item(card):
    if 'title' in card and 'name' not in card:
        return dict(card)
    href = '/zh/cards/?card=' + str(card.get('id', ''))
    return {'kind': 'Card', 'title': card.get('name', ''),
            'code': card.get('publicCode', ''), 'text': card.get('abilityText', ''),
            'href': href, 'source_url': 'https://riftref.org' + href,
            'image_url': card.get('imageUrl'),
            'localizedBaseName': card.get('localizedBaseName'),
            'englishName': card.get('englishName', '')}


def _dedup(cards):
    result, seen = [], set()
    for card in cards:
        item = _item(card)
        key = (item.get('title') or item.get('code') or '').casefold()
        if key and key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _distance_one(a, b):
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    for i in range(len(b)):
        if a == b[:i] + b[i+1:]:
            return True
    return False


# Manual glyph-similarity tie-breaks, curated from common simplified-Chinese forms.
# This is an explicit short allowlist, not an inference from Unicode character names;
# it only ranks one-substitution candidates and never creates a candidate by itself.
_SIMILAR_SHAPES = {frozenset(pair) for pair in ('鹫鹭', '腾滕', '兰栏')}


def _similar_shape(a, b):
    if len(a) != len(b):
        return False
    differences = [(x, y) for x, y in zip(a, b) if x != y]
    return len(differences) == 1 and frozenset(differences[0]) in _SIMILAR_SHAPES


def _homophone_index():
    """Index Chinese card names by every one-character gap; also return exact names."""
    global _DEFAULT_HOMOPHONE_INDEX
    if _DEFAULT_HOMOPHONE_INDEX is None:
        gaps, lengths = {}, set()
        exact = {alias for alias in _ALIASES['nicknames']}
        for card in _DEFAULT_CARDS:
            for name in {card.get('name') or '', card.get('localizedBaseName') or ''}:
                exact.add(name)
                # Two-character names collide with too many ordinary words.
                if not re.fullmatch(r'[一-鿿]{3,}', name):
                    continue
                lengths.add(len(name))
                for i in range(len(name)):
                    gaps.setdefault((name[:i], name[i + 1:]), []).append((name, card))
        _DEFAULT_HOMOPHONE_INDEX = (gaps, sorted(lengths, reverse=True), exact - {''})
    return _DEFAULT_HOMOPHONE_INDEX


def correct_unique_homophones(text):
    """Replace one-character homophone typos that can only mean one card.

    Returns the corrected text and ``[(typo, card), ...]``. A typo matching
    several different cards is left alone so the user is still asked.
    """
    from riftsearch import _char_pron

    gaps, lengths, exact = _homophone_index()
    corrections = []
    taken = [match.span() for name in exact if name in text
             for match in re.finditer(re.escape(name), text)]
    replacements = []
    for length in lengths:
        for start in range(len(text) - length + 1):
            end = start + length
            token = text[start:end]
            if token in exact or any(left <= start and end <= right for left, right in taken):
                continue
            matches = {}
            for i, char in enumerate(token):
                for name, card in gaps.get((token[:i], token[i + 1:]), ()):
                    if _char_pron(char) & _char_pron(name[i]):
                        matches.setdefault(card.get('name') or name, (name, card))
            if len(matches) != 1:
                continue
            name, card = next(iter(matches.values()))
            taken.append((start, end))
            replacements.append((start, end, name))
            if all(typo != token for typo, _ in corrections):
                corrections.append((token, card))
    for start, end, name in sorted(replacements, reverse=True):
        text = text[:start] + name + text[end:]
    return text, corrections


def _approximate_phrase(phrase, cards):
    from riftsearch import _homophones

    possible = []
    fragments = []
    similar_shapes = set()
    for card in cards:
        name = card.get('name', card.get('title', ''))
        base = card.get('localizedBaseName') or ''
        windows = set()
        for value in (name, base):
            for size in ((len(phrase),) if len(phrase) == 2 else
                         (len(phrase) - 1, len(phrase), len(phrase) + 1)):
                if size >= 2:
                    windows.update(value[i:i + size] for i in range(len(value) - size + 1))
        similar = [window for window in windows if _distance_one(phrase, window)]
        if similar or (base and phrase == base):
            index = len(possible)
            possible.append(card)
            if any(_similar_shape(phrase, window) for window in similar):
                similar_shapes.add(index)
            fragments.extend({'id': str(index), 'name': window} for window in sorted(similar)
                             if len(window) == len(phrase))
    homophones = {int(card['id']) for start in range(0, len(fragments), 20)
                  for card in _homophones(phrase, fragments[start:start + 20])}
    def score(pair):
        index, card = pair
        return (0 if phrase == card.get('localizedBaseName') else
                1 if index in similar_shapes else
                2 if index in homophones else 3,
                0 if any(_distance_one(phrase, (card.get(field) or '')[-len(phrase):])
                         for field in ('name', 'localizedBaseName', 'title')) else 1,
                index)
    ranked = sorted(enumerate(possible), key=score)
    return [(score(pair), pair[1]) for pair in ranked]


def _approximate(phrase, cards):
    """Prefer the longest matching fragment, then base names and homophones."""
    for size in range(len(phrase), 1, -1):
        matches = []
        for offset in range(len(phrase) - size + 1):
            fragment = phrase[offset:offset + size]
            ranked = _approximate_phrase(fragment, cards)
            if ranked:
                quality = ranked[0][0][:2]
                matches.append((quality, -offset, offset, fragment, ranked))
        if matches:
            _, _, offset, fragment, ranked = min(matches, key=lambda match: match[:2])
            return offset, fragment, _dedup(card for _, card in ranked)[:5]
    return 0, phrase, []


def _partial_name_index(cards):
    names = {}
    for card in cards:
        for field in ('localizedBaseName', 'name'):
            name = card.get(field) or ''
            if not re.fullmatch(r'[一-鿿]{3,}', name):
                continue
            for size in range(2, len(name)):
                for part in (name[:size], name[-size:]):
                    if part not in _RULE_WORDS:
                        names.setdefault(part, []).append(card)
    return {part: _dedup(matches) for part, matches in names.items()}


def _positioned_name_spans(text):
    """Return plausible name spans after card actions and in card-like subjects."""
    spans = []
    stop = r'(?=再|然后|并|接着|之后|随后|同时|而后|接下来|然后再|时|后|能|可|会|吗|呢|的|、|和|与|及|，|。|？|\?|！|!|$)'
    generic = {'单位', '单位牌', '装备', '装备牌', '法术', '法术牌', '反应牌', '牌', '卡牌',
               '费用', '目标', '规则', '技能', '效果', '手牌'}
    for match in re.finditer(r'(?:打出|打(?!入|破|败)|使用|召唤|召|指定|选择)'
                             r'(?P<lead>了|一张|一名|一个|这张|那张|的|：|:|\s)*'
                             r'(?P<name>[一-鿿]{1,16}?)' + stop, text):
        start, end = match.span('name')
        name = match.group('name')
        lead = match.group('lead') or ''
        if (name.startswith(('后', '再', '然后', '并', '接着', '随后', '之后', '时', '的')) or
                name in generic or name in _RULE_WORDS or
                any(word in name for word in _RULE_WORDS) or _QUANTITY.search(name) or
                name.startswith(('一张','一名','一个')) or
                re.search(r'一张|一名|一个', lead) or
                any(word in name for word in ('单位牌','法术牌','装备牌','反应牌'))):
            continue
        # Keep only the card-like portion before action/grammar words.
        name = re.split(r'(?:打出|打|使用|召唤|指定|选择|在场|在战场|移动|结算|触发|效果|技能|费用|怎么办|怎么|如何|什么|能否|能不能|吗|呢)', name)[0]
        end = start + len(name)
        if name and name not in generic and looks_like_unknown_card_name(name):
            spans.append((start, end, name))
    for subject in _SUBJECT_PATTERNS:
        for match in subject.finditer(text):
            name = match.group('name')
            if (name not in generic and name not in _RULE_WORDS and
                    name not in ('我方', '敌方', '对方', '单位', '英雄') and
                    not name.startswith(('我方', '敌方', '对方')) and
                    not any(word in name for word in _RULE_WORDS) and
                    not _QUANTITY.search(name) and looks_like_unknown_card_name(name)):
                spans.append((*match.span('name'), name))
    if _CLAUSE_ACTION_RE.search(text):
        for match in _CLAUSE_PATTERN.finditer(text):
            name = match.group('name')
            if (not name.startswith(('这张卡', '那张卡', '刚才那张', '这张', '那张', '该卡', '它')) and
                    not any(word in name for word in _RULE_WORDS) and
                    not _QUANTITY.search(name) and looks_like_unknown_card_name(name)):
                spans.append((*match.span('name'), name))
    return spans


def has_unresolved_card_position(text, mentions=()):
    """Whether explicit card syntax contains a plausible name not parsed locally."""
    parsed = []
    for mention in mentions:
        needle = mention.get('mention', '')
        if needle and needle in text:
            offset = 0
            nlen = len(needle)
            while (pos := text.find(needle, offset)) >= 0:
                parsed.append((pos, pos + nlen))
                offset = pos + nlen
    for start, end, _ in _positioned_name_spans(text):
        if not any(start < parsed_end and parsed_start < end for parsed_start, parsed_end in parsed):
            return True
    # A two-character catalog fragment can precede a predicate before any action.
    for part in (_DEFAULT_PARTIAL_INDEX or {}).keys():
        if part not in text:
            continue
        if not looks_like_unknown_card_name(part):
            continue
        plen = len(part)
        offset = 0
        while (start := text.find(part, offset)) >= 0:
            end = start + plen
            offset = start + plen
            prefix, suffix = text[:start], text[end:]
            subject_start = not prefix.strip(' ，,，') or _PARTIAL_SUBJ_PREFIX_RE.fullmatch(prefix)
            if subject_start and _PARTIAL_UNRESOLVED_PRED_RE.match(suffix):
                if not any(start < pe and ps < end for ps, pe in parsed):
                    return True
    return False


def can_skip_semantic_recognition(mentions, question=None):
    """Skip only exact mentions with no remaining plausible card-position name."""
    return (bool(mentions) and all(
        mention.get('status') == 'resolved' and
        any(card.get('title') and card.get('code') for card in mention.get('candidates', []))
        for mention in mentions) and
        not (question and has_unresolved_card_position(question, mentions)))


def _single_char_is_coordinated_card(text, start, end, index, cards):
    """Allow a one-character title in a coordinated list beside another exact card."""
    if not re.search(r'(?:移动|打出|打|使用|召唤|结算|触发|效果|在场|技能)', text):
        return False
    left = text[max(0, start - 12):start]
    right = text[end:min(len(text), end + 16)]
    for alias, values in index.items():
        if len(alias) < 2 or not values:
            continue
        left_coordinated = bool(re.search(re.escape(alias) + r'[、和与及]$', left))
        right_coordinated = bool(re.match(r'^[、和与及]' + re.escape(alias), right))
        if left_coordinated or right_coordinated:
            return True
    for card in cards:
        name = card.get('localizedBaseName') or card.get('name') or ''
        if len(name) < 3:
            continue
        fragments = {name[:size] for size in range(2, len(name))}
        fragments.update(name[-size:] for size in range(2, len(name)))
        if any(re.search(r'[、和与及]' + re.escape(fragment) + r'$', left) or
                   re.match(r'^[、和与及]' + re.escape(fragment), right)
                   for fragment in fragments):
            return True
    return False


def resolve_mentions(text, cards=None, history=None):
    """Return dictionaries with mention, status, candidates and optional interpretation."""
    global _DEFAULT_ALIAS_INDEX, _DEFAULT_MATCH_INDEX, _DEFAULT_PARTIAL_INDEX
    is_default = cards is None
    if is_default:
        cards = _DEFAULT_CARDS
    elif isinstance(cards, dict):
        cards = cards['cards']
    cards = list(cards)
    if is_default and _DEFAULT_ALIAS_INDEX is not None:
        index = _DEFAULT_ALIAS_INDEX
    else:
        index = {}
        for card in cards:
            for field in ('name', 'localizedBaseName', 'englishName', 'publicCode', 'title', 'code'):
                value = card.get(field)
                if isinstance(value, str) and value:
                    index.setdefault(value.casefold(), []).append(card)
        for alias, definition in _ALIASES['nicknames'].items():
            index[alias.casefold()] = index.get(definition['base'].casefold(), [])
        if is_default:
            _DEFAULT_ALIAS_INDEX = index
    if is_default:
        if _DEFAULT_MATCH_INDEX is None:
            _DEFAULT_MATCH_INDEX = [(alias, matches, _normalize_surface(alias)[0])
                                    for alias, matches in index.items()]
        match_index = _DEFAULT_MATCH_INDEX
    else:
        match_index = [(alias, matches, _normalize_surface(alias)[0])
                       for alias, matches in index.items()]
    found = []
    folded = text.casefold()
    normalized_text, normalized_positions = _normalize_surface(text)
    # “<英雄名>头/传奇” elsewhere in the question identifies that hero's legend;
    # apply it to every mention of the same base name so the user is not asked
    # to disambiguate an identity the sentence already made explicit.
    legend_overrides = {}
    legend_tags = None

    def _legends_for(alias_name, matched_cards):
        nonlocal legend_tags
        from referee import champion_tag_aliases, find_legend_mentions
        if legend_tags is None:
            legend_tags = champion_tag_aliases(cards)
        probes = [alias_name]
        for card in matched_cards:
            base = (card.get('localizedBaseName') or '').strip()
            if base and base not in probes:
                probes.append(base)
        for probe in probes:
            legends = [
                v for _, values in find_legend_mentions(probe + '传奇', cards, legend_tags)
                for v in values
            ]
            if legends:
                return legends
        return []

    has_context = bool(_CONTEXT.search(text))
    color_items = _ALIASES['colors'].items()
    nicknames = _ALIASES['nicknames']
    for alias, matches, normalized_alias in match_index:
        if not matches:
            continue
        in_folded = alias in folded
        check_norm = bool(normalized_alias and normalized_alias != alias.casefold() and normalized_alias in normalized_text)
        if not in_folded and not check_norm:
            continue
        spans = set()
        if in_folded:
            offset = 0
            alen = len(alias)
            while (position := folded.find(alias, offset)) >= 0:
                end = position + alen
                spans.add((position, end))
                if alias not in legend_overrides and _LEGEND_SUFFIX_RE.match(text[end:end + 14]):
                    legends = _legends_for(alias, matches)
                    if legends:
                        legend_overrides[alias] = legends
                offset = position + 1
        if check_norm:
            offset = 0
            nlen = len(normalized_alias)
            while (position := normalized_text.find(normalized_alias, offset)) >= 0:
                start = normalized_positions[position]
                end = normalized_positions[position + nlen - 1] + 1
                spans.add((start, end))
                offset = position + 1
        for start, end in sorted(spans):
            if (len(alias) == 1 and not has_context and
                    not _single_char_is_coordinated_card(text, start, end, index, cards)):
                continue
            if normalized_alias.isascii() and ((start and text[start-1].isascii() and text[start-1].isalnum()) or
                                               (end < len(text) and text[end].isascii() and text[end].isalnum())):
                continue
            if alias in _RULE_WORDS and not _CONTEXT.search(text[max(0, start-5):end+6]):
                continue
            selected = matches
            prefix = text[max(0, start-2):start]
            color = None
            if prefix:
                for char, domain in color_items:
                    if prefix.endswith(char) or prefix.endswith(char + '色'):
                        color = domain
                        break
            legend_candidates = legend_overrides.get(alias, [])
            if legend_candidates and not color:
                # “<英雄名>头/传奇” names the legend; a unique legend is an
                # exact resolution rather than another ambiguous base-name list.
                selected = legend_candidates
            elif color:
                selected = [c for c in matches if color in c.get('domains', [])]
            elif len(_dedup(selected)) > 1 and any(
                (c.get('localizedBaseName') or '').strip() for c in selected
            ):
                # Include the champion's Legend card for both canonical base names
                # and Chinese nicknames (e.g. 剑姬 -> 菲奥娜 -> 无双剑姬).
                legends = _legends_for(alias, selected)
                if legends:
                    selected = list(selected) + legends
            candidates = _dedup(selected)
            # Alternate printings share one display name and are one card for
            # confirmation purposes.  Only a genuinely distinct set needs a
            # button; a unique candidate is safe to confirm directly.
            status = 'resolved' if len(candidates) == 1 else 'ambiguous' if candidates else 'unknown'
            alias_confirmation = nicknames.get(alias, {}).get('requires_confirmation')
            if len(candidates) > 1 and alias_confirmation:
                status = 'ambiguous'
            mention = text[start:end]
            interpretation = ''
            if color and len(candidates) == 1:
                color_prefix = _COLOR_PREFIX_RE.search(prefix).group()
                display = color_prefix + mention
                interpretation = f'{display}按{color}域理解为 {candidates[0]["title"]}'
                if alias_confirmation:
                    start -= len(color_prefix)
                    mention = display
            found.append((start, end, {'mention': mention, 'status': status,
                                      'candidates': candidates, 'interpretation': interpretation}))
    # Prefer the longest overlapping exact name, preserving independent mentions.
    accepted = []
    for entry in sorted(found, key=lambda e: (-(e[1]-e[0]), e[0])):
        if not any(entry[0] < e[1] and e[0] < entry[1] for e in accepted):
            accepted.append(entry)
    def free(start, end):
        return not any(start < e[1] and e[0] < end for e in accepted)

    if is_default and _DEFAULT_PARTIAL_INDEX is None:
        _DEFAULT_PARTIAL_INDEX = _partial_name_index(cards)
    partial_index = _DEFAULT_PARTIAL_INDEX if is_default else _partial_name_index(cards)
    # Shortened names need an explicit action or a coordinated exact card.
    partial_found = []
    has_text_action = bool(_CLAUSE_ACTION_RE.search(text))
    for part, candidates in partial_index.items():
        if part not in text:
            continue
        if not looks_like_unknown_card_name(part):
            continue
        plen = len(part)
        offset = 0
        while (start := text.find(part, offset)) >= 0:
            end = start + plen
            offset = start + plen
            if not free(start, end):
                continue
            prefix = text[:start]
            suffix = text[end:]
            # A prefix inside a longer unbroken noun is not a complete span.
            if _PARTIAL_CJK_START_RE.match(suffix) and not _PARTIAL_SUFFIX_OK_RE.match(suffix):
                continue
            subject_start = (not prefix.strip(' ，,，') or
                             bool(_PARTIAL_SUBJ_PREFIX_RE.fullmatch(prefix)))
            predicate_follows = bool(_PARTIAL_PRED_RE.match(suffix))
            positioned = (is_strong_card_position(text, part) or
                          bool(_PARTIAL_ACTION_END_RE.search(prefix)) or
                          bool(_PARTIAL_COORD_PRE_RE.search(prefix)) or
                          bool(_PARTIAL_COORD_POST_RE.match(suffix)) or
                          (subject_start and predicate_follows) or
                          (subject_start and _PARTIAL_ALREADY_RE.match(suffix) and
                           bool(_CLAUSE_ACTION_RE.search(suffix))) or
                          (_PARTIAL_CLAUSE_PRE_RE.search(prefix) and
                           _PARTIAL_CLAUSE_Q_RE.match(suffix) and
                           has_text_action) or
                          (_CLAUSE_ACTION_RE.search(prefix) and
                           _PARTIAL_CLAUSE_Q_RE.match(suffix)))
            if not positioned:
                continue
            # A unique title can be either a prefix or suffix. Multiple titles
            # qualify only as an explicit prefix query and always need choice 0.
            prefix_candidates = [card for card in candidates
                                 if (card.get('localizedBaseName') or card.get('title') or '').startswith(part)]
            selected = candidates if len(candidates) == 1 else prefix_candidates
            if len(candidates) > 1 and (not is_strong_card_position(text, part) or len(selected) < 2):
                continue
            if selected:
                partial_found.append((start, end, {'mention': part, 'status': 'unknown',
                    'candidates': selected, 'interpretation': '卡名简称候选，需确认'}))
    for entry in sorted(partial_found, key=lambda e: (-(e[1]-e[0]), e[0])):
        if free(entry[0], entry[1]):
            accepted.append(entry)

    # Treat a coordinated list as card positions only if an item is already
    # recognized, then independently check each remaining complete item.
    coordinated_word = r'(?:(?![和与及])[一-鿿]){2,8}'
    for group in re.finditer(coordinated_word + r'(?:[、和与及]' + coordinated_word + r')+', text):
        if not any(group.start() < end and start < group.end() for start, end, _ in accepted):
            continue
        for item in re.finditer(coordinated_word, group.group()):
            start, end = group.start() + item.start(), group.start() + item.end()
            phrase = item.group()
            if not free(start, end) or not looks_like_unknown_card_name(phrase):
                continue
            ranked = _approximate_phrase(phrase, cards)
            candidates = _dedup(card for score, card in ranked if score[0] <= 2)
            if candidates:
                accepted.append((start, end, {'mention': phrase, 'status': 'unknown',
                    'candidates': candidates[:5], 'interpretation': '并列卡名候选，需确认'}))

    # Parse each action's bounded name span independently. This handles lists
    # such as “先打出A再打出B” without treating the entire verb chain as a name.
    for start, end, phrase in _positioned_name_spans(text):
        if phrase == '大鸟':
            continue  # The curated bird alias below supplies a bounded candidate list.
        if not free(start, end):
            continue
        ranked = _approximate_phrase(phrase, cards)
        candidates = _dedup(card for score, card in ranked if score[0] <= 2)[:5]
        accepted.append((start, end, {'mention': phrase, 'status': 'unknown',
                                      'candidates': candidates,
                                      'interpretation': '强位置卡名候选，需确认' if candidates else '未找到卡牌'}))

    for match in re.finditer('大鸟', text):
        if free(*match.span()):
            def bird_tag(card):
                return any('鸟' in str(t) or 'bird' in str(t).casefold()
                           for t in card.get('tags', []))
            def bird_name(card):
                name = card.get('name', card.get('title', '')).casefold()
                english = card.get('englishName', '').casefold()
                return (not any(word in name + english for word in ('鸦', '鸽', 'crow', 'pigeon'))
                        and any(word in name + english for word in
                                ('鸟', '鹰', '鹭', '凤', 'bird', 'eagle', 'heron', 'phoenix')))
            def excluded_bird(card):
                name = (card.get('name', card.get('title', '')) + ' ' +
                        card.get('englishName', '')).casefold()
                types = card.get('superTypes', []) + card.get('cardTypes', [])
                token = any(str(t).casefold() in ('token', '指示物') for t in types)
                return token or any(word in name for word in ('鸦', '鸽', 'crow', 'pigeon'))
            tagged = [c for c in cards if bird_tag(c) and not excluded_bird(c)]
            tagged.sort(key=lambda c: not bird_name(c))
            birds = tagged + [c for c in cards if not bird_tag(c) and not excluded_bird(c) and bird_name(c)]
            accepted.append((*match.span(), {'mention': match.group(), 'status': 'unknown',
                                             'candidates': _dedup(birds)[:8], 'interpretation': '鸟类候选，需确认'}))
    for pattern_index, pattern in enumerate(_PATTERNS):
        explicit_card_marker = pattern_index == 0
        for match in pattern.finditer(text):
            start, end = match.span(1)
            phrase = match.group(1)
            # A coordinated phrase can contain a separately matched exact card.
            # Inspect the tail after the final conjunction independently.
            for separator in ('和', '与', '及', '跟'):
                if separator in phrase:
                    position = phrase.rfind(separator) + 1
                    start += position
                    phrase = phrase[position:]
            if (phrase.startswith(('它的', '这张', '那张', '该卡', '刚才那张', '这个', '那个', '牌有'))
                    or phrase in ('卡牌', '卡名', '简称')):
                continue
            if any(term in phrase for term in ('阶段', '规则', '单位', '法术对决')):
                continue
            original_start, original_phrase = start, phrase
            # Strip grammatical markers repeatedly, preserving the actual name.
            prefixes = ('请问', '如果', '然后', '对手的', '对手', '我方的', '敌方的', '我方', '我的', '你的',
                        '能否', '是否', '可以', '可否', '启动', '发动', '让', '将', '把', '再', '后', '时',
                        '另一个', '一个', '一名', '一张', '这名', '那名', '这张', '那张')
            while True:
                prefix = next((p for p in prefixes if phrase.startswith(p) and len(phrase) > len(p)+1), None)
                if not prefix:
                    break
                start += len(prefix)
                phrase = phrase[len(prefix):]
            while phrase.endswith(('吗', '呢', '了')) and len(phrase) > 2:
                phrase, end = phrase[:-1], end-1
            for suffix in ('这张卡', '那张卡', '这张牌', '那张牌', '卡牌'):
                if phrase.endswith(suffix) and len(phrase) > len(suffix) + 1:
                    phrase = phrase[:-len(suffix)]
                    end -= len(suffix)
            if (not free(start, end) or phrase in _RULE_WORDS or phrase.startswith('的')
                    or phrase in ('这张卡', '那张卡', '卡牌', '对手')):
                continue
            # Quantified expressions are grammar, not approximate card names.
            if (_QUANTITY.search(phrase) or _QUANTITY.search(original_phrase) or
                    (_FUNCTIONAL.search(phrase) and any(word in phrase for word in _RULE_WORDS))):
                continue
            alternatives = [(start, phrase)]
            if original_phrase != phrase:
                alternatives.append((original_start, original_phrase))
            ranked_forms = []
            for form_start, form in alternatives:
                offset, fragment, candidates = _approximate(form, cards)
                if candidates:
                    ranked = _approximate_phrase(fragment, cards)
                    quality = ranked[0][0][:3]
                    position_is_strong = is_strong_card_position(text, form)
                    strong_candidates = [
                        card for score, card in ranked
                        if score[0] == 0 or
                        (score[0] <= 2 and (position_is_strong or
                         len(fragment) == len(card.get('localizedBaseName') or '')))
                    ]
                    if explicit_card_marker:
                        strong_candidates = [card for _, card in ranked]
                    complete = offset == 0 and len(fragment) == len(form)
                    ranked_forms.append((not complete, -len(fragment), quality,
                                         form_start != start, form_start, form, strong_candidates))
            if ranked_forms:
                _, _, _, _, start, phrase, near = min(ranked_forms, key=lambda item: item[:4])
                end = start + len(phrase)
            else:
                near = []
            # Never turn a fragment cut from a complete rules term into a card name.
            if any(term != phrase and len(term) > len(phrase) and phrase in term
                   and term in text[max(0, start-len(term)+1):min(len(text), end+len(term)-1)]
                   for term in _RULE_WORDS):
                continue
            if not free(start, end) or phrase in _RULE_WORDS:
                continue
            if not near and (not looks_like_unknown_card_name(phrase) or
                             not (explicit_card_marker or is_strong_card_position(text, phrase))):
                continue
            accepted.append((start, end, {'mention': phrase, 'status': 'unknown',
                                          'candidates': _dedup(near),
                                          'interpretation': '近似候选，需确认' if near else '未找到卡牌'}))
    for match in _PRONOUN.finditer(text):
        if free(*match.span()):
            previous = history
            if isinstance(previous, dict) and 'candidates' in previous:
                previous = previous['candidates'] if previous.get('status') == 'resolved' else []
            if isinstance(previous, dict):
                previous = [previous]
            candidates = _dedup(previous or [])
            if not candidates and match.group() in ('它', '这张', '那张'):
                continue
            accepted.append((*match.span(), {'mention': match.group(),
                'status': 'resolved' if len(candidates) == 1 else 'ambiguous' if candidates else 'prompt_only',
                'candidates': candidates, 'interpretation': '历史指代' if candidates else '缺少历史指代'}))
    result, seen = [], set()
    for _, _, mention in sorted(accepted, key=lambda e: e[0]):
        key = mention['mention'].casefold().strip()
        if key not in seen:
            seen.add(key)
            result.append(mention)
    # If the same message already resolved a specific card (e.g. "莉莉娅 仙灵小鹿"),
    # resolve subsequent bare-name shorthands ("莉莉娅") to that exact card instead
    # of prompting the user for disambiguation.
    resolved_ids = {
        (c.get('code') or c.get('title'))
        for m in result if m.get('status') == 'resolved'
        for c in (m.get('candidates') or [])
        if c.get('code') or c.get('title')
    }
    if resolved_ids:
        for m in result:
            if m.get('status') == 'ambiguous':
                in_msg = [c for c in (m.get('candidates') or [])
                          if (c.get('code') or c.get('title')) in resolved_ids]
                if len(in_msg) == 1:
                    m['status'] = 'resolved'
                    m['candidates'] = in_msg
                    m['interpretation'] = ''
    return result
