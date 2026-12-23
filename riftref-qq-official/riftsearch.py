"""In-process search over migrated RiftRef snapshots and current OpenRift sources."""
from functools import lru_cache
import json, os, re, threading
from pathlib import Path
from pypinyin import Style, pinyin
from referee import (search as source_search, load_sources, champion_tag_aliases,
                     find_legend_mentions, clean)
import datafiles
import dataset_build

ROOT=Path(__file__).resolve().parent
SITE='https://riftref.org'
_NORM_RE=re.compile(r'[\W_]+')
_TERM_RE=re.compile(r'[a-z0-9.-]+|[一-鿿]{2,}')
_CJK_RUN_RE=re.compile(r'[一-鿿]{2,}')
_RULE_NUM_RE=re.compile(r'\d{3}(?:\.[\da-z]+)*',re.I)
_PARTIAL_CODE_RE=re.compile(r'[a-z]+-\d+[a-z]?',re.I)
_ALT_CODE_RE=re.compile(r'\d+[a-z]/',re.I)


def _norm(value):
    return _NORM_RE.sub('', str(value or '')).casefold()


def _add_bigrams(postings, doc_id, s):
    seen = set()
    n = len(s)
    for i in range(n - 1):
        bg = s[i:i + 2]
        if bg not in seen:
            seen.add(bg)
            postings.setdefault(bg, []).append(doc_id)


def _candidates_for_terms(postings, terms, total_len):
    if not terms or any(len(t) < 2 for t in terms):
        return range(total_len)
    matched = set()
    for t in terms:
        p1 = postings.get(t[:2])
        if not p1:
            continue
        if len(t) >= 4:
            p2 = postings.get(t[-2:])
            if not p2:
                continue
            if len(p1) <= len(p2):
                p2_set = set(p2)
                for doc_id in p1:
                    if doc_id in p2_set:
                        matched.add(doc_id)
            else:
                p1_set = set(p1)
                for doc_id in p2:
                    if doc_id in p1_set:
                        matched.add(doc_id)
        else:
            matched.update(p1)
    return matched


def _build_indexes(d):
    items = d.get('items') or []
    cards = d.get('cards') or []
    index_items = d.get('index') or []
    items_by_kind = {'Card': [], 'Rule': [], 'FAQ': [], 'Errata': []}
    item_folded = {}
    card_items_by_code = {}
    card_items_by_code_cf = {}
    card_items_by_norm_title = {}
    card_items_by_alias_cf = {}
    rule_folded = []
    rule_postings = {}
    for x in items:
        kind = x.get('kind')
        if kind in items_by_kind:
            items_by_kind[kind].append(x)
        title_cf = (x.get('title', '') + ' ' + x.get('parentTitle', '')).casefold()
        text_cf = x.get('text', '').casefold()
        code_cf = str(x.get('code', '')).casefold()
        item_folded[id(x)] = (title_cf, text_cf, code_cf)
        if kind == 'Rule':
            doc_id = len(rule_folded)
            rule_folded.append((x, title_cf, text_cf, code_cf))
            _add_bigrams(rule_postings, doc_id, title_cf + ' ' + text_cf)
        if kind == 'Card':
            code = x.get('code')
            if code and code not in card_items_by_code:
                card_items_by_code[code] = x
            if code_cf:
                card_items_by_code_cf.setdefault(code_cf, []).append(x)
            nt = _norm(x.get('title', ''))
            if nt:
                card_items_by_norm_title.setdefault(nt, []).append(x)
            for a in x.get('aliases', []) or ():
                acf = str(a).casefold()
                if acf:
                    card_items_by_alias_cf.setdefault(acf, []).append(x)

    site_folded = []
    site_postings = {}
    for x in index_items:
        title_cf = (x.get('title', '') + ' ' + x.get('parentTitle', '')).casefold()
        text_cf = x.get('text', '').casefold()
        lang = x.get('language')
        doc_id = len(site_folded)
        site_folded.append((x, lang, title_cf, text_cf))
        _add_bigrams(site_postings, doc_id, title_cf + ' ' + text_cf)

    cards_by_code = {}
    cards_by_code_cf = {}
    cards_by_name = {}
    cards_by_name_cf = {}
    cards_by_norm_name = {}
    cards_by_norm_en = {}
    cards_by_base = {}
    for c in cards:
        code = c.get('publicCode', '')
        if code:
            cards_by_code.setdefault(code, c)
            cards_by_code_cf.setdefault(code.casefold(), c)
        name = c.get('name', '')
        if name:
            cards_by_name.setdefault(name, []).append(c)
            cards_by_name_cf.setdefault(name.casefold(), c)
            cards_by_norm_name.setdefault(_norm(name), []).append(c)
        en = c.get('englishName', '')
        if en:
            cards_by_norm_en.setdefault(_norm(en), []).append(c)
        base = c.get('localizedBaseName', '')
        if base:
            cards_by_base.setdefault(base, []).append(c)

    other_codes_by_name = {}
    for name, variants in cards_by_name.items():
        codes = sorted({c.get('publicCode') for c in variants if c.get('publicCode')})
        other_codes_by_name[name] = codes

    def _index_rules(rules):
        by_code = {}
        by_prefix = {}
        for r in rules or ():
            rc = str(r.get('code', '')).casefold()
            if not rc:
                continue
            by_code.setdefault(rc, []).append(r)
            parts = rc.split('.')
            for i in range(1, len(parts)):
                pref = '.'.join(parts[:i])
                by_prefix.setdefault(pref, []).append(r)
        return by_code, by_prefix

    core_by_code, core_by_prefix = _index_rules(d.get('core'))
    tourn_by_code, tourn_by_prefix = _index_rules(d.get('tournament'))
    current_core_codes = {str(c.get('code') or '').strip() for c in (d.get('core') or ()) if c.get('code')}
    return {
        'items_by_kind': items_by_kind,
        'item_folded': item_folded,
        'card_items_by_code': card_items_by_code,
        'card_items_by_code_cf': card_items_by_code_cf,
        'card_items_by_norm_title': card_items_by_norm_title,
        'card_items_by_alias_cf': card_items_by_alias_cf,
        'cards_by_code': cards_by_code,
        'cards_by_code_cf': cards_by_code_cf,
        'cards_by_name': cards_by_name,
        'cards_by_name_cf': cards_by_name_cf,
        'cards_by_norm_name': cards_by_norm_name,
        'cards_by_norm_en': cards_by_norm_en,
        'cards_by_base': cards_by_base,
        'other_codes_by_name': other_codes_by_name,
        'core_by_code': core_by_code,
        'core_by_prefix': core_by_prefix,
        'tourn_by_code': tourn_by_code,
        'tourn_by_prefix': tourn_by_prefix,
        'current_core_codes': current_core_codes,
        'rule_folded': rule_folded,
        'rule_postings': rule_postings,
        'site_folded': site_folded,
        'site_postings': site_postings,
        'src': d,
        'cards_len': len(cards),
        'items_len': len(items),
    }


_INDEX_LOCK = threading.RLock()
_INDEX_CACHE = {}


def get_indexes(data=None):
    d = data or DATA
    key = id(d)
    idx = _INDEX_CACHE.get(key)
    if idx is not None and idx['src'] is d and idx['cards_len'] == len(d.get('cards') or ()) and idx['items_len'] == len(d.get('items') or ()):
        return idx
    built = _build_indexes(d)
    with _INDEX_LOCK:
        if len(_INDEX_CACHE) >= 8 and id(DATA) in _INDEX_CACHE:
            keep = {id(DATA): _INDEX_CACHE[id(DATA)]}
            _INDEX_CACHE.clear()
            _INDEX_CACHE.update(keep)
        _INDEX_CACHE[key] = built
    return built


def load_data(root=ROOT):
    try:
        return dataset_build.build_search_data(datafiles.load_dataset(root))
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError('RiftRef 迁移资料缺失或无效') from exc
DATA=load_data()
get_indexes(DATA)
DATA_SOURCE=datafiles.load_dataset(ROOT)['source']
SOURCE_DATA=load_sources(str(ROOT/'data'/'sources.json'))


_FTS_INDEX = None
_FTS_LOCK = threading.Lock()


def _get_fts_index():
    global _FTS_INDEX
    idx = _FTS_INDEX
    if idx is not None:
        return idx
    with _FTS_LOCK:
        if _FTS_INDEX is None:
            from riftref_core.fts_search import FieldWeightedFTS
            _FTS_INDEX = FieldWeightedFTS(DATA.get('items', []))
        return _FTS_INDEX


def reload_if_changed(root=ROOT):
    """Hot-reload DATA and DATA_SOURCE when RIFTREF_DATA_DIR changes."""
    global DATA, DATA_SOURCE, _FTS_INDEX
    reloaded, dataset = datafiles.reload_if_changed(root)
    if not reloaded:
        return False
    new_data = dataset_build.build_search_data(dataset)
    new_idx = _build_indexes(new_data)
    with _INDEX_LOCK:
        DATA = new_data
        DATA_SOURCE = dataset['source']
        _INDEX_CACHE.clear()
        _INDEX_CACHE[id(DATA)] = new_idx
    with _FTS_LOCK:
        _FTS_INDEX = None
    return True


def _source_kind(entry):
    """Classify a source entry by content, not by assuming every non-rule is errata."""
    title=str(entry.get('title',''))
    text=str(entry.get('text',''))
    url=str(entry.get('url',''))
    if 'Rule' in title:
        return 'Rule'
    if 'FAQ' in title:
        return 'FAQ'
    if ('/errata/' in url or '勘误信息' in text or 'correctedRulesText' in text
            or '[新文本' in text):
        return 'Errata'
    if ('openrift.app/cards/' in url or text.startswith('类型：')
            or '中文印刷名：' in text):
        return 'Card'
    return 'Errata'


SOURCE_KINDS={id(entry): _source_kind(entry) for entry in SOURCE_DATA}
ERRATA_SOURCES=[entry for entry in SOURCE_DATA if SOURCE_KINDS[id(entry)]=='Errata']
RULE_SOURCES=[entry for entry in SOURCE_DATA if SOURCE_KINDS[id(entry)]=='Rule']
FAQ_SOURCES=[entry for entry in SOURCE_DATA if SOURCE_KINDS[id(entry)]=='FAQ']


def _normalize_identity(value):
    return _NORM_RE.sub('',str(value or '')).casefold()


def _identity_names(code, name):
    names={_normalize_identity(name)} if name else set()
    idx=get_indexes(DATA)
    card=idx['cards_by_code_cf'].get(str(code or '').casefold())
    if card:
        for field in ('name','englishName','localizedBaseName'):
            if card.get(field):
                names.add(_normalize_identity(card[field]))
    names.discard('')
    return names


def _source_matches_card(entry, code, name):
    """Whether an errata entry belongs to the requested card identity."""
    normalized_code=_normalize_identity(code)
    keywords=[value for value in entry.get('keywords',[]) if isinstance(value,str)]
    if normalized_code and any(_normalize_identity(value).startswith(normalized_code)
                               for value in keywords):
        return True
    names=_identity_names(code,name)
    if not names:
        return True
    if any(_normalize_identity(value) in names for value in keywords):
        return True
    if _normalize_identity(entry.get('title','')) in names:
        return True
    if not keywords:
        text=_normalize_identity(entry.get('text',''))
        return any(value in text for value in names)
    return False


def _item_matches_card(item, code, name):
    if _normalize_identity(item.get('code','')) == _normalize_identity(code):
        return True
    names=_identity_names(code,name)
    title=_normalize_identity(item.get('title',''))
    return bool(names) and any(title==value or title.startswith(value) or value in title
                               for value in names)


def _pack(x):
    href=x.get('href')
    source_url=SITE+href if isinstance(href,str) and href.startswith('/') else (x.get('source_url') or x.get('url') or '')
    return {**x,'source_url':source_url}


DOMAIN_COLORS={'Fury':'红','Calm':'绿','Mind':'蓝','Body':'橙','Order':'黄','Chaos':'紫'}

def _card_attribute_line(card):
    """Return a compact, source-grounded stat line for card evidence."""
    parts=[]
    card_types=[str(value).strip() for value in card.get('cardTypes', [])
                if str(value).strip()]
    if card_types:
        parts.append('类型：'+'、'.join(card_types))
    domains=[]
    for value in card.get('domains', []) or []:
        domain=str(value).strip()
        if not domain:
            continue
        color=DOMAIN_COLORS.get(domain)
        domains.append(f'{domain}({color})' if color else domain)
    if domains:
        parts.append('域：'+'、'.join(domains))
    for field,label in (('energy','费用'),('power','符能'),('might','战力')):
        value=str(card.get(field) or '').strip()
        if value:
            parts.append(f'{label}：{value}')
    return '｜'.join(parts)

def _card_text(card):
    ability=str(card.get('abilityText') or '')
    attributes=_card_attribute_line(card)
    if not attributes:
        return ability
    return attributes+('\n'+ability if ability else '')

def _card_item(card):
    href='/zh/cards/?card='+str(card.get('id',''))
    return {'kind':'Card','title':card.get('name',''),'code':card.get('publicCode',''),
            'text':_card_text(card),'href':href,'source_url':SITE+href,
            'image_url':card.get('imageUrl'),'localizedBaseName':card.get('localizedBaseName'),
            'englishName':card.get('englishName','')}
_RULEBOOKS=((re.compile(r'核心规则|core rules?',re.I),re.compile(r'核心规则|core rules',re.I)),
            (re.compile(r'赛事规则|比赛规则|tournament rules?',re.I),re.compile(r'赛事规则|tournament rules',re.I)))
_WANTS_DOCUMENT_RE=re.compile(r'地址|链接|网址|网页|网站|页面|原文|全文|文档|下载|在哪|哪里|英文|英语|english|link|url|website|where',re.I)


def _requested_rulebooks(query,lang,index):
    """Pages of the rulebooks a query asks for as documents.

    English pages share no words with a Chinese query, so term matching alone
    cannot find them. Rules questions that merely mention a rulebook return [].
    """
    if not _WANTS_DOCUMENT_RE.search(query): return []
    titles=[title for asked,title in _RULEBOOKS if asked.search(query)]
    pages=[x for title in titles for x in index
           if x.get('kind')=='Rule' and '#' not in x.get('href','')
           and title.search(x.get('title','')) and lang in (None,x.get('language'))]
    return sorted(pages,key=lambda x:x.get('language')!='zh-CN')


def _terms(text):
    terms=_TERM_RE.findall(text.casefold())
    for run in _CJK_RUN_RE.findall(text):
        terms.extend(run[i:i+2] for i in range(len(run)-1))
    return list(dict.fromkeys(terms))


@lru_cache(maxsize=4096)
def _char_pron(char):
    return frozenset(pinyin(char,style=Style.NORMAL,heteronym=True)[0])


def _homophones(query,cards):
    """Find a one-character homophone against full or localized base names."""
    matches=[]
    seen=set()
    qlen=len(query)
    for c in cards:
        for name in {c.get('name',''),c.get('localizedBaseName','')}:
            if not name or len(name)!=qlen: continue
            dif=[i for i,(a,b) in enumerate(zip(name,query)) if a!=b]
            if len(dif)==1 and (_char_pron(query[dif[0]]) & _char_pron(name[dif[0]])):
                key=c.get('id') or c.get('name')
                if key not in seen:
                    matches.append(c); seen.add(key)
                break
    return matches[:20]

def mentioned_ambiguous_cards(text,data=None):
    d=data or DATA; aliases={}; found={}
    confirmed_names=re.findall(r'已确认卡牌：([^\n]+)',text)
    confirmed_bases={c.get('localizedBaseName','') for c in d['cards']
                     if c.get('localizedBaseName') and any(
                         c.get('name','').casefold()==name.strip().casefold()
                         or c.get('publicCode','').casefold()==name.strip().casefold()
                         for name in confirmed_names)}
    text=re.sub(r'\n已确认卡牌：[^\n]+','',text)
    folded=text.casefold()
    exact_names={c.get('name','') for c in d['cards']
                 if c.get('name') and c.get('name')!=c.get('localizedBaseName')
                 and c['name'].casefold() in folded}
    exact_english={c.get('englishName','') for c in d['cards']
                   if c.get('englishName') and c['englishName'].casefold() in folded}
    exact_codes={c.get('publicCode','') for c in d['cards']
                 if c.get('publicCode') and c['publicCode'].casefold() in folded}
    exact_bases=confirmed_bases|{c.get('localizedBaseName','') for c in d['cards']
                                if (c.get('name') in exact_names or c.get('englishName') in exact_english
                                    or c.get('publicCode') in exact_codes)
                                and c.get('localizedBaseName')}
    for _,legend_cards in find_legend_mentions(text,d['cards'],champion_tag_aliases(d['cards'])):
        for card in legend_cards:
            item=next((x for x in d['items'] if x.get('kind')=='Card' and card.get('publicCode')==x.get('code')),None)
            if item: found.setdefault(item.get('title'),item)
    single_char_names=set(re.findall(r'([一-鿿])(?:的(?:效果|技能|卡面)|效果|技能|是什么|怎么|如何|移动|触发)',text))
    for card in d['cards']:
        for alias in (card.get('name',''),card.get('localizedBaseName',''),card.get('englishName','')):
            if len(alias)>=2 and alias.casefold() in text.casefold(): aliases.setdefault(alias.casefold(),[]).append(card)
            elif len(alias)==1 and alias in single_char_names: aliases.setdefault(alias.casefold(),[]).append(card)
    for alias,cards in sorted(aliases.items(),key=lambda p:-len(p[0])):
        distinct={c.get('id'):c for c in cards if c.get('id')}
        if len(distinct)>1:
            for c in distinct.values():
                item=next((x for x in d['items'] if x.get('kind')=='Card' and c.get('publicCode')==x.get('code')),None)
                if item: found.setdefault(item.get('title'),item)
    if not found and not exact_bases:
        chinese_runs=re.findall(r'[一-鿿]{2,}',text)
        lengths=sorted({len(c.get('name','')) for c in d['cards']
                        if 2<=len(c.get('name',''))<=5 and re.fullmatch(r'[一-鿿]+',c.get('name',''))})
        for run in chinese_runs:
            for length in lengths:
                for start in range(max(0,len(run)-length+1)):
                    typo=run[start:start+length]
                    for card in _homophones(typo,d['cards']):
                        item=next((x for x in d['items'] if x.get('kind')=='Card' and x.get('code')==card.get('publicCode')),None)
                        if item:
                            found.setdefault(item.get('title'),{**item,'homophone_query':typo,
                                'text':'【同音错字候选，需确认】\n'+item.get('text','')})
    # Keep nicknamed champions alongside an ambiguous legend/champion in the
    # same question, so choosing the list does not silently omit that entity.
    for nickname,base in {'男枪':'格雷福斯'}.items():
        if nickname in text:
            for card in d['cards']:
                if card.get('localizedBaseName')==base and '英雄单位' in card.get('cardTypes',[]):
                    item=next((x for x in d['items'] if x.get('kind')=='Card' and card.get('publicCode')==x.get('code')),None)
                    if item: found.setdefault(item.get('title'),item)
    remaining=[]
    for item in found.values():
        card=next((c for c in d['cards'] if c.get('publicCode')==item.get('code')),None)
        if card and card.get('localizedBaseName') in exact_bases: continue
        canonical=search('card',card_name=item.get('title',''),limit=1)
        if canonical:
            normalized=canonical[0]
            if '同音错字候选' in item.get('text',''):
                normalized={**normalized,'text':'【同音错字候选，需确认】\n'+normalized.get('text',''),
                            'homophone_query':item.get('homophone_query')}
            item=normalized
        remaining.append(item)
    return remaining[:8]

def mentioned_ambiguous_card_groups(text,data=None):
    d=data or DATA
    candidates=mentioned_ambiguous_cards(text,d)
    groups={}
    for item in candidates:
        card=next((c for c in d['cards'] if c.get('publicCode')==item.get('code')),None)
        if not card: continue
        label=card.get('localizedBaseName') or card.get('name') or item.get('title','卡牌')
        groups.setdefault(label,[]).append(item)
    return [{'name':name,'results':items} for name,items in groups.items()
            if len(items)>1 or any('同音错字候选' in item.get('text','') for item in items)]

def search_fix_enabled():
    """Return whether the task 34 D1 retrieval fixes are enabled (default: on)."""
    return os.environ.get('RIFTREF_SEARCH_FIX', 'on').strip().casefold() != 'off'


def search(kind=None,query='',card_name='',rule_number='',limit=6,data=None,domains='',card_type='',offset=0):
    d=data or DATA; q=(query or card_name or rule_number).strip(); k=(kind or '').lower()
    fix=search_fix_enabled()
    if fix and k=='card' and card_name.strip():
        # The card name is the identity; query is only extra context for the
        # model, so it must not turn a valid card lookup into zero results.
        q=card_name.strip()
    if not q and k!='card_search_page': return []
    kinds={'rule':'Rule','tournament_rule':'Rule','faq':'FAQ','errata':'Errata','card':'Card'}
    if k=='site_index':
        idx=get_indexes(d)
        terms=_terms(q); arr=[]
        lang='en' if re.search(r'英文|英语|english',q,re.I) else 'zh-CN' if re.search(r'中文|汉语|chinese',q,re.I) else None
        site_folded=idx['site_folded']
        for doc_id in _candidates_for_terms(idx['site_postings'], terms, len(site_folded)):
            x, x_lang, title, text = site_folded[doc_id]
            if lang and x_lang != lang: continue
            score=sum(5 if t in title else 1 if t in text else 0 for t in terms)
            if score: arr.append((score,x))
        arr.sort(key=lambda y:(-y[0],bool(y[1].get('passage')),y[1].get('href','')))
        books=_requested_rulebooks(q,lang,d['index'])
        ranked=books+[x for _,x in arr if x not in books]
        return [_pack(x) for x in ranked[:limit]]
    if k=='card_search_page':
        groups=[[t.strip().casefold() for t in g.split('|') if t.strip()] for g in q.split('&') if g.strip()]
        allowed=set(filter(None,(domains or card_name).split(','))); ctype=card_type or rule_number; found=[]
        type_aliases={'unit':'单位','hero':'英雄单位','champion':'英雄单位',
                      'spell':'法术','gear':'装备','battlefield':'战场',
                      'legend':'传奇','rune':'符文','token':'指示物'}
        ctype_terms=[type_aliases.get(term.strip().casefold(), term.strip())
                     for term in re.split(r'[,，|]', ctype) if term.strip()] if ctype else []
        for c in d['cards']:
            if allowed and not set(c.get('domains',[]))<=allowed: continue
            if ctype_terms and not any(term.casefold() in t.casefold()
                                       for term in ctype_terms
                                       for t in c.get('cardTypes',[])): continue
            txt=(c.get('abilityText','')+' '+c.get('englishAbilityText','')).casefold()
            if groups and not all(any(term in txt for term in group) for group in groups): continue
            found.append(c)
        page_start=max(0,int(offset or 0))
        page=found[page_start:page_start+max(0,limit)]
        if page:
            page_text=(f'候选 {len(found)} 张；本次第 {page_start+1}–'
                       f'{page_start+len(page)} 张；须逐张核对印刷文本与当前勘误。')
        else:
            page_text=f'候选 {len(found)} 张；本次无更多候选；须逐张核对印刷文本与当前勘误。'
        return [{'kind':'CardSearch','title':'卡牌筛选结果','text':page_text,'source_url':SITE+'/zh/cards/'}]+[_card_item(c) for c in page]
    idx=get_indexes(d)
    target=kinds.get(k)
    candidates=idx['items_by_kind'].get(target, []) if target else d['items']
    if k=='errata' and card_name:
        candidates=[x for x in candidates if _item_matches_card(x, card_name, query)]
    q_cf=q.casefold()
    q_norm=_norm(q)
    if k in ('','card'):
        cards=idx['items_by_kind']['Card'] if target=='Card' or not target else [x for x in candidates if x.get('kind')=='Card']
        exact=[]
        seen_ids=set()
        for bucket in (
            idx['card_items_by_norm_title'].get(q_norm, ()),
            idx['card_items_by_code_cf'].get(q_cf, ()),
            idx['card_items_by_alias_cf'].get(q_cf, ()),
        ):
            for x in bucket:
                if id(x) not in seen_ids:
                    seen_ids.add(id(x)); exact.append(x)
        if not exact and k=='card':
            catalog_matches=list(idx['cards_by_norm_name'].get(q_norm, ()))
            for c in idx['cards_by_norm_en'].get(q_norm, ()):
                if c not in catalog_matches: catalog_matches.append(c)
            code_hit=idx['cards_by_code_cf'].get(q_cf)
            if code_hit and code_hit not in catalog_matches:
                catalog_matches.append(code_hit)
            if len(q)==1:
                catalog_matches.extend(idx['cards_by_base'].get(q, ()))
            if not catalog_matches and len(q)>1:
                catalog_matches=[c for c in d['cards'] if q_cf in c.get('publicCode','').casefold()]
            cat_by_code={c.get('publicCode'): c for c in catalog_matches if c.get('publicCode')}
            exact=[{**idx['card_items_by_code'][code], 'localizedBaseName': c.get('localizedBaseName')}
                   for code, c in cat_by_code.items() if code in idx['card_items_by_code']]
            if len(q)==1:
                indexed_codes={x.get('code') for x in exact}
                exact.extend(_card_item(c) for c in catalog_matches if c.get('publicCode') not in indexed_codes)
        if not exact and k=='card':
            alias=re.search(r'([一-鿿A-Za-z]+)(?:的)?(?:传奇头|传奇牌|传奇|头)',q)
            if alias:
                name=alias.group(1); base={'男枪':'格雷福斯'}.get(name,name)
                tags={c.get('englishName','').partition(',')[0].casefold() for c in idx['cards_by_base'].get(base, ()) if '英雄单位' in c.get('cardTypes',[])}
                ids={c['id'] for c in d['cards'] if '传奇' in c.get('cardTypes',[]) and tags.intersection(t.casefold() for t in c.get('tags',[]))}
                exact=[x for x in cards if any(cid in x.get('href','') for cid in ids)]
        if not exact:
            item_folded=idx['item_folded']
            exact=[x for x in cards if q_cf in item_folded.get(id(x), ('','',''))[0] or q_cf in item_folded.get(id(x), ('','',''))[1]]
        if not exact and k=='card':
            names={c['name'] for c in _homophones(q,d['cards'])}
            exact=[{**x,'text':'【同音错字候选，需确认】\n'+x.get('text','')} for x in cards if x.get('title') in names]
        if k=='card' and exact:
            names=[]
            for item in exact:
                card=idx['cards_by_code'].get(item.get('code'))
                name=(card or {}).get('name') or item.get('title')
                if name not in names: names.append(name)
            normalized=[]
            marker=next((item for item in exact if '需确认' in item.get('text','')), None)
            for name in names:
                variants=idx['cards_by_name'].get(name, ())
                if not variants: continue
                requested=next((c for c in variants if q_cf==c.get('publicCode','').casefold()),None)
                if not requested and _PARTIAL_CODE_RE.fullmatch(q):
                    partial=[c for c in variants if c.get('publicCode','').partition('/')[0].casefold()==q_cf]
                    if len(partial)==1: requested=partial[0]
                primary=requested or min(variants,key=lambda c:(not bool(c.get('localizedBaseName')),
                    bool(_ALT_CODE_RE.search(c.get('publicCode',''))),c.get('publicCode','').casefold()))
                primary_item=idx['card_items_by_code'].get(primary.get('publicCode')) or _card_item(primary)
                primary_item={**primary_item,'localizedBaseName':primary.get('localizedBaseName'),
                              'englishName':primary.get('englishName','')}
                if primary_item:
                    if marker:
                        primary_item={**primary_item,'text':'【同音错字候选，需确认】\n'+primary_item.get('text',''),
                                      'homophone_query':marker.get('homophone_query')}
                    normalized.append(primary_item)
            if normalized: exact=normalized
        candidates=exact if k=='card' else candidates
    number=rule_number or (q if _RULE_NUM_RE.fullmatch(q) else '')
    terms=_terms(q); ranked=[]
    if k in ('faq', 'errata') and not card_name and q:
        fts_kind = 'FAQ' if k == 'faq' else 'Errata'
        fts_hits = _get_fts_index().search(q, kind=fts_kind, limit=limit)
        for rank_idx, hit in enumerate(fts_hits):
            ranked.append((1000 - rank_idx, hit))
        if len(ranked) >= limit:
            candidates = []
    # O(1) fast path for exact/prefix rule-number lookup!
    if number and k in ('rule', 'tournament_rule'):
        num_cf = number.casefold()
        if k == 'tournament_rule':
            exact_rules = idx['tourn_by_code'].get(num_cf, ())
            prefix_rules = idx['tourn_by_prefix'].get(num_cf, ())
        else:
            exact_rules = idx['core_by_code'].get(num_cf, ())
            prefix_rules = idx['core_by_prefix'].get(num_cf, ())
            if fix and not exact_rules and not prefix_rules:
                exact_rules = idx['tourn_by_code'].get(num_cf, ())
                prefix_rules = idx['tourn_by_prefix'].get(num_cf, ())
        for r in exact_rules:
            ranked.append((100, r))
        for r in prefix_rules:
            ranked.append((50, r))
        candidates = []
    elif not number and k in ('rule', 'tournament_rule') and terms:
        rule_folded = idx['rule_folded']
        for doc_id in _candidates_for_terms(idx['rule_postings'], terms, len(rule_folded)):
            x, title, text, _ = rule_folded[doc_id]
            score = sum(5 if t in title else 2 if t in text else 0 for t in terms)
            if score:
                ranked.append((score, x))
        candidates = []
    item_folded = idx['item_folded']
    num_cf = number.casefold() if number else ''
    for x in candidates:
        folded_tuple = item_folded.get(id(x))
        if folded_tuple is not None:
            title, text, code = folded_tuple
        else:
            text=x.get('text','').casefold(); title=(x.get('title','')+' '+x.get('parentTitle','')).casefold(); code=str(x.get('code','')).casefold()
        if number and x.get('kind')=='Rule':
            score=100 if code==num_cf else 50 if code.startswith(num_cf+'.') else 0
            if score and x not in idx['core_by_code'].get(code, ()) and x not in idx['tourn_by_code'].get(code, ()):
                continue
        else:
            single_base=k=='card' and len(q)==1 and (q==x.get('localizedBaseName') or q_norm==_norm(x.get('title','')))
            score=60 if single_base else 50 if x.get('text','').startswith('【同音错字候选') else sum(5 if t in title else 2 if t in text else 0 for t in terms)
        if score: ranked.append((score,x))
    ranked.sort(key=lambda z:(-z[0],z[1].get('code',''),z[1].get('href','')))
    packed=[]; seen=set()
    for _,x in ranked:
        y=_pack(x); ident=y.get('title') if y.get('kind')=='Card' else (y.get('kind'),y.get('href'))
        if ident in seen: continue
        seen.add(ident)
        if y.get('kind')=='Card':
            card=idx['cards_by_code'].get(y.get('code')) or idx['cards_by_name_cf'].get(y.get('title','').casefold())
            text=y.get('text','')
            printed=(card.get('abilityText',''),card.get('englishAbilityText','')) if card else ()
            normalized_text=' '.join(text.split())
            if card and card.get('tags') and not any(
                    value and normalized_text.endswith(' '.join(value.split())) for value in printed):
                tags=card['tags']
                suffix=r'(?<!\S)'+r'\s+'.join(re.escape(tag) for tag in tags)+r'\s*$'
                y['text']=re.sub(suffix,lambda match: '标签：'+match.group(0).strip(), text)
            y['text']=clean(clean(y.get('text',''),'zh'),'en')
            if card:
                y['code']=card.get('publicCode',y.get('code',''))
                y['image_url']=card.get('imageUrl')
                attributes=_card_attribute_line(card)
                if attributes and not y.get('text','').startswith(attributes):
                    y['text']=attributes+('\n'+y.get('text','') if y.get('text','') else '')
                all_codes=idx['other_codes_by_name'].get(card.get('name'), ())
                others=[c for c in all_codes if c!=y['code']]
                if others: y['text']+='\n其他印刷编号：'+'、'.join(others)
            key=_norm(y.get('title',''))
            if d['errata'].get(key): y['text']+='\n当前勘误：'+' '.join(e.get('text','') for e in d['errata'][key])
        packed.append(y)
        if len(packed)>=limit: break
    if k in ('','rule','faq','errata') and len(packed)<limit:
        if k=='errata':
            if card_name:
                source_entries=[entry for entry in ERRATA_SOURCES
                                if _source_matches_card(entry, card_name, query)]
                results=source_search(q,source_entries,limit=limit)
                if not results:
                    results=source_entries[:limit]
            else:
                results=source_search(q,ERRATA_SOURCES,limit=limit)
        else:
            if k=='rule':
                source_entries=RULE_SOURCES
            elif k=='faq':
                source_entries=FAQ_SOURCES
            else:
                source_entries=SOURCE_DATA
            results=source_search(q,source_entries,limit=limit)
        for e in results:
            if any(x.get('title')==e['title'] for x in packed): continue
            kind='Rule' if 'Rule' in e['title'] else ('FAQ' if 'FAQ' in e['title'] else 'Errata')
            if k=='errata':
                kind='Errata'
            elif k in ('','rule','faq'):
                kind=SOURCE_KINDS.get(id(e),kind)
            packed.append({'kind':kind,'title':e['title'],'text':e['text'],'source_url':e['url'],'code':''})
            if len(packed)>=limit: break
    if k in ('', 'rule') and limit > 1:
        from referee import stun_reminder_evidence
        reminders = stun_reminder_evidence(q)
        if reminders:
            packed = [item for item in packed if item.get('code') != reminders[0].get('code')]
            packed = packed[:limit-1] + reminders[:1]
    return packed
