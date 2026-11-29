"""Shared card text cleaning, rune/resource rendering, and champion/legend helpers."""
import re

CN_KEYWORDS = (
    '反应', '迅捷', '待命', '法盾', '游走', '急速', '壁垒', '瞬息', '强攻', '坚守',
    '部署', '装配', '伏击', '百炼', '增益', '强力', '绝念', '预知', '鼓舞', '强化',
    '回响', '缴械', '狩猎', '灵便', '燃烧', '唯我', '流转', '洞察', '亮出', '后排',
    '获得', '眩晕',
)
CN_COLORS = ('红色', '蓝色', '绿色', '橙色', '黄色', '紫色')
CN_NUMERALS = {2: '两', 3: '三', 4: '四', 5: '五', 6: '六', 7: '七', 8: '八', 9: '九', 10: '十'}
CN_COST_KEYWORDS = {'强化', '装配', '回响', '流转'}
_CN_RUNE_TOKEN = r'(?:A|C|' + '|'.join(CN_COLORS) + r')'
_CN_RESOURCE_RUN = re.compile(r'(?:\{\{' + _CN_RUNE_TOKEN + r'\}\}){2,}')
_CN_RUNE_AFTER_NUMBER = re.compile(r'(\{\{\d+\}\})(?=\{\{' + _CN_RUNE_TOKEN + r'\}\})')

EN_RUNE_NAMES = {
    'body': 'Body rune',
    'calm': 'Calm rune',
    'chaos': 'Chaos rune',
    'fury': 'Fury rune',
    'mind': 'Mind rune',
    'order': 'Order rune',
    'rainbow': 'any rune',
}
_EN_RESOURCE_TOKEN = re.compile(r':rb_(?:energy_(\d+)|rune_([a-z]+)):', re.I)
_EN_RESOURCE_RUN = re.compile(r'(?::rb_(?:energy_\d+|rune_[a-z]+):){2,}', re.I)
CHAMPION_NICKNAMES = {'男枪': '格雷福斯'}


def _cn_rune_phrase(token, count):
    label = '任意' if token == 'A' else ('紫色' if token == 'C' else token)
    if count == 1:
        return label + '符文'
    quantity = CN_NUMERALS.get(count, str(count))
    return f'{quantity}枚{label}符文'


def _join_cn_components(parts):
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] + '和' + parts[1]
    return '、'.join(parts[:-1]) + '和' + parts[-1]


def _render_cn_rune_run(run):
    tokens = re.findall(r'\{\{(.*?)\}\}', run)
    parts = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        count = 1
        while index + 1 < len(tokens) and tokens[index + 1] == token:
            count += 1
            index += 1
        parts.append(_cn_rune_phrase(token, count))
        index += 1
    return _join_cn_components(parts)


def _join_en_components(parts):
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2:
        return parts[0] + ' and ' + parts[1]
    return ', '.join(parts[:-1]) + ', and ' + parts[-1]


def _render_en_resource_run(run):
    tokens = _EN_RESOURCE_TOKEN.findall(run)
    if len(tokens) < 2:
        return run
    for _, name in tokens:
        if name and name.lower() not in EN_RUNE_NAMES:
            return run
    parts = []
    index = 0
    while index < len(tokens):
        energy, name = tokens[index]
        if energy:
            count = 1
            while index + 1 < len(tokens) and tokens[index + 1][0] == energy:
                count += 1
                index += 1
            parts.append(f'{energy} Energy' if count == 1 else f'{count} Energy')
        else:
            after_energy = bool(index and tokens[index - 1][0])
            name = name.lower()
            count = 1
            while (index + 1 < len(tokens) and tokens[index + 1][1]
                   and tokens[index + 1][1].lower() == name):
                count += 1
                index += 1
            label = EN_RUNE_NAMES[name]
            if count > 1:
                parts.append(f'{count} {label}s')
            elif after_energy:
                parts.append('1 ' + label)
            else:
                parts.append(label)
        index += 1
    return _join_en_components(parts)


def _clean_cn_token(token):
    if token == '>>':
        return ' '
    if token in ('S', 's'):
        return '战力'
    if token in ('T', '横置'):
        return '横置'
    if token == 'A':
        return '任意符文'
    if token == 'C':
        return '紫色符文'
    if token.isdigit():
        return f'{token}点法力'
    if token in CN_COLORS:
        return token + '符文'
    suffix = token.endswith('>')
    body = token[:-1] if suffix else token
    body = body[1:] if body.startswith('>') else body
    if body == '已强化':
        return '已强化时：'
    level = re.fullmatch(r'等级(\d+)', body)
    if level:
        return f'达到等级{level.group(1)}时：'
    keyword = next((word for word in CN_KEYWORDS if body.startswith(word)), None)
    if keyword:
        rest = body[len(keyword):]
        if keyword in CN_COST_KEYWORDS and rest:
            costs = []
            while rest:
                number = re.match(r'\d+', rest)
                color = next((name for name in CN_COLORS if rest.startswith(name)), None)
                if number:
                    costs.append(number.group() + '点法力')
                    rest = rest[number.end():]
                elif color:
                    count = 0
                    while rest.startswith(color):
                        count += 1
                        rest = rest[len(color):]
                    costs.append(_cn_rune_phrase(color, count))
                elif rest.startswith('A'):
                    count = len(rest) - len(rest.lstrip('A'))
                    costs.append(_cn_rune_phrase('A', count))
                    rest = rest[count:]
                elif rest.startswith('C'):
                    count = len(rest) - len(rest.lstrip('C'))
                    costs.append(_cn_rune_phrase('C', count))
                    rest = rest[count:]
                else:
                    return token
            return keyword + ('（支付' + '和'.join(costs) + '）' if costs else '')
        if rest and not rest.isdigit():
            return token
        return keyword + ((' ' + rest) if rest else '') + ('：' if suffix else '')
    return token


def _clean_en_token(token):
    resource = re.fullmatch(r':rb_(?:energy_(\d+)|rune_([a-z]+)|might|exhaust):', token, re.I)
    if resource:
        if resource.group(1):
            return f'{resource.group(1)} Energy'
        if resource.group(2):
            return EN_RUNE_NAMES.get(resource.group(2).lower(), token)
        return 'Might' if 'might' in token.lower() else 'exhaust'
    bracket = re.fullmatch(r'\[([^\[\]]+)\]', token)
    if bracket:
        value = bracket.group(1).strip()
        if value == '>':
            return '—'
        if value == '>>':
            return ' '
        if value.lower() in ('e', 't', 'exhaust'):
            return 'exhaust'
        if value.lower() in ('m', 's', 'might'):
            return 'Might'
        if value.isdigit():
            return f'{value} Energy'
        return value
    return token


def clean(text, language='zh'):
    text = str(text or '')
    if language in ('中文', 'zh', 'zh-CN'):
        text = _CN_RUNE_AFTER_NUMBER.sub(r'\1和', text)
        text = _CN_RESOURCE_RUN.sub(lambda match: _render_cn_rune_run(match.group()), text)
        return re.sub(r'\{\{(.*?)\}\}', lambda match: _clean_cn_token(match.group(1)), text).strip()
    text = _EN_RESOURCE_RUN.sub(lambda match: _render_en_resource_run(match.group()), text)
    text = re.sub(r':rb_(?:energy_\d+|rune_[a-z]+|might|exhaust):',
                  lambda match: _clean_en_token(match.group()), text, flags=re.I)
    text = re.sub(r'\[([^\[\]]+)\]', lambda match: _clean_en_token(match.group()), text)
    text = re.sub(r'(?<=Energy)(?=(?:Body|Calm|Chaos|Fury|Mind|Order|any rune))', ' and 1 ', text)
    return text.strip()


def champion_tag_aliases(cards):
    aliases = {}
    for card in cards:
        if '英雄单位' not in card.get('cardTypes', []):
            continue
        tag = card.get('englishName', '').partition(',')[0]
        base = card.get('localizedBaseName', '')
        if base and tag in card.get('tags', []):
            for alias in (base, tag):
                aliases.setdefault(alias.casefold(), set()).add(tag.casefold())
    for nickname, base in CHAMPION_NICKNAMES.items():
        if base.casefold() in aliases:
            aliases[nickname.casefold()] = aliases[base.casefold()]
    return aliases


def find_legend_mentions(text, cards, champion_tags):
    for alias, tags in sorted(champion_tags.items(), key=lambda pair: -len(pair[0])):
        word = re.escape(alias)
        if alias.isascii():
            word = r'(?<![a-z])' + word + r'(?![a-z])'
        marker = r'(?:传奇头|传奇牌|传奇|头)(?!疼|痛|晕|发|部|颅|脑|绪)'
        match = re.search(
            r'(?:' + word + r'\s*(?:的\s*)?' + marker + r'|' + marker + r'\s*(?:的\s*)?' + word + r')',
            text, re.I,
        )
        if match:
            legends = [
                card for card in cards
                if '传奇' in card.get('cardTypes', [])
                and tags.intersection(t.casefold() for t in card.get('tags', []))
            ]
            if legends:
                yield match.group(), legends
