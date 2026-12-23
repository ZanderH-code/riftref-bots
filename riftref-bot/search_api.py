import asyncio
import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from urllib.parse import urlencode
import base64
import zlib

from fastapi import FastAPI, HTTPException, Query

from referee import (build_homophone_index, card_domain_and_tags, champion_tag_aliases,
                     find_legend_mentions, homophone_candidates)

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("RIFTREF_DATA_DIR", ROOT / "data"))
SITE = "https://riftref.org"
KINDS = {"rule": "Rule", "tournament_rule": "Rule", "faq": "FAQ", "errata": "Errata", "card": "Card"}
ACTION_CODES = {
    "打出": ("328", "329", "337", "349"),
    "结算": ("327", "328", "329", "337", "349"),
}
PLAY_STEPS = {"354", "355.1", "355.2", "355.2.a", "356", "357", "358", "359", "337.2"}
_RULE_NUM_RE = re.compile(r"(?<!\d)\d{3}(?:\.(?:\d+|[a-z]))*(?!\d)", re.I)
_TERM_RE = re.compile(r"[A-Za-z0-9.-]+|[\u4e00-\u9fff]{2,}")
_NAME_KEY_RE = re.compile(r"[\W_]+")
app = FastAPI(title="RiftRef referee search", docs_url=None, redoc_url=None)


def load_items(zh_source=None, editions=None):
    source = zh_source if zh_source is not None else json.loads((DATA / "site-search.zh-CN.json").read_text(encoding="utf-8"))
    editions = editions if editions is not None else json.loads((DATA / "rule-editions.json").read_text(encoding="utf-8"))
    old = {item["supersedes"] for group in editions.values() for item in group.values()
           if item.get("supersedes")}
    current_ids = {key for key, item in editions.get("zh-CN", {}).items()
                   if item.get("kind") == "core_rules" and key not in old}
    items = [item for item in source["items"]
             if item.get("kind") in ("Rule", "FAQ", "Errata", "Card")
             and not any(f"/{version}/" in item.get("href", "") for version in old)]
    core = [item for item in items if item.get("kind") == "Rule"
            and "核心规则" in item.get("parentTitle", "")
            and any(f"/{source_id}/" in item.get("href", "") for source_id in current_ids)]
    tournament_ids = {key for key, item in editions.get("zh-CN", {}).items()
                      if item.get("kind") == "tournament_rules" and key not in old}
    tournament = [item for item in items if item.get("kind") == "Rule"
                  and any(f"/{source_id}/" in item.get("href", "") for source_id in tournament_ids)]
    return items, core, tournament


def _build_fts_index(items):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.execute("CREATE VIRTUAL TABLE items_fts USING fts5(idx UNINDEXED, kind UNINDEXED, title, text, tokenize='trigram')")
    conn.executemany(
        "INSERT INTO items_fts(idx, kind, title, text) VALUES (?, ?, ?, ?)",
        ((i, item.get("kind", ""), (item.get("title", "") + " " + item.get("parentTitle", "")), item.get("text", ""))
         for i, item in enumerate(items)),
    )
    return conn


def _fts_candidates(kind_value, terms):
    long_terms = [t for t in terms if len(t) >= 3]
    if not long_terms or _FTS_CONN is None:
        return ITEMS_BY_KIND.get(kind_value, ())
    query = " OR ".join('"' + t.replace('"', '""') + '"' for t in long_terms[:8])
    try:
        with _FTS_LOCK:
            rows = _FTS_CONN.execute(
                "SELECT idx FROM items_fts WHERE items_fts MATCH ? AND kind = ? LIMIT 120",
                (query, kind_value),
            ).fetchall()
        if rows:
            return [ITEMS[row[0]] for row in rows if 0 <= row[0] < len(ITEMS)]
    except sqlite3.Error:
        pass
    return ITEMS_BY_KIND.get(kind_value, ())


def _index_rules(rules):
    by_code = {}
    by_prefix = {}
    folded = []
    for item in rules:
        code = str(item.get("code", "")).casefold()
        title = item.get("title", "").casefold()
        text = item.get("text", "").casefold()
        folded.append((item, code, title, text))
        if code:
            by_code.setdefault(code, []).append(item)
            parts = code.split(".")
            for i in range(1, len(parts)):
                by_prefix.setdefault(".".join(parts[:i]), []).append(item)
    return by_code, by_prefix, folded


def _build_indexes(data_dir):
    global DATA, ITEMS, CORE_RULES, TOURNAMENT_RULES, EDITIONS, OLD_EDITIONS
    global SITE_INDEX, CARDS, CATALOG, CARD_DETAILS, CHAMPION_TAGS, HOMOPHONE_INDEX
    global RELATED_NAME_TEXT, ERRATA_BY_NAME, _LOADED_REALPATH, _FTS_CONN
    global ITEMS_BY_KIND, ITEM_FOLDED, CORE_BY_CODE, CORE_BY_PREFIX, CORE_FOLDED
    global TOURN_BY_CODE, TOURN_BY_PREFIX, TOURN_FOLDED, CARDS_BY_EXACT, FAQ_ERRATA_FOLDED
    prev_data = DATA
    DATA = Path(data_dir)
    try:
        zh_source = json.loads((DATA / "site-search.zh-CN.json").read_text(encoding="utf-8"))
        editions = json.loads((DATA / "rule-editions.json").read_text(encoding="utf-8"))
        items, core_rules, tournament_rules = load_items(zh_source=zh_source, editions=editions)
        old_editions = {entry["supersedes"] for group in editions.values() for entry in group.values()
                        if entry.get("supersedes")}
        en_source = json.loads((DATA / "site-search.en.json").read_text(encoding="utf-8"))
        site_index = [
            item for src in (zh_source, en_source)
            for item in src["items"]
            if not any(f"/{version}/" in item.get("href", "") for version in old_editions)
        ]
        items_by_kind = {"Rule": [], "FAQ": [], "Errata": [], "Card": []}
        item_folded = {}
        faq_errata_folded = []
        for item in items:
            k = item.get("kind", "")
            if k in items_by_kind:
                items_by_kind[k].append(item)
            t_cf = (item.get("title", "") + " " + item.get("parentTitle", "")).casefold()
            x_cf = item.get("text", "").casefold()
            item_folded[id(item)] = (t_cf, x_cf)
            if k in ("FAQ", "Errata"):
                faq_errata_folded.append((item, k, (item.get("title", "") + " " + item.get("text", "")).casefold()))
        cards = items_by_kind["Card"]
        cards_by_exact = {}
        for item in cards:
            seen_keys = set()
            for alias in (item.get("title", ""), *item.get("aliases", ()), str(item.get("code", ""))):
                acf = alias.casefold().strip()
                if acf and acf not in seen_keys:
                    seen_keys.add(acf)
                    cards_by_exact.setdefault(acf, []).append(item)
        catalog = json.loads((DATA / "cards-catalog.zh-CN.json").read_text(encoding="utf-8"))["cards"]
        card_details = {f"/zh/cards/?card={card['id']}": card for card in catalog}
        champion_tags = champion_tag_aliases(catalog)
        homophone_index = build_homophone_index(catalog)
        related_name_text = {id(item): name_key(item.get("title", "") + " " + item.get("text", ""))
                             for item in items if item.get("kind") in ("FAQ", "Errata")}
        errata_by_name = {}
        for _item in items_by_kind["Errata"]:
            if NEW_TEXT.search(_item.get("text", "")):
                errata_by_name.setdefault(name_key(_item["title"]), []).append(_item)
        core_by_code, core_by_prefix, core_folded = _index_rules(core_rules)
        tourn_by_code, tourn_by_prefix, tourn_folded = _index_rules(tournament_rules)
        fts_conn = _build_fts_index(items)
    except Exception:
        DATA = prev_data
        raise
    ITEMS, CORE_RULES, TOURNAMENT_RULES = items, core_rules, tournament_rules
    EDITIONS, OLD_EDITIONS, SITE_INDEX = editions, old_editions, site_index
    CARDS, CATALOG, CARD_DETAILS = cards, catalog, card_details
    CHAMPION_TAGS, HOMOPHONE_INDEX = champion_tags, homophone_index
    RELATED_NAME_TEXT, ERRATA_BY_NAME = related_name_text, errata_by_name
    ITEMS_BY_KIND, ITEM_FOLDED = items_by_kind, item_folded
    CORE_BY_CODE, CORE_BY_PREFIX, CORE_FOLDED = core_by_code, core_by_prefix, core_folded
    TOURN_BY_CODE, TOURN_BY_PREFIX, TOURN_FOLDED = tourn_by_code, tourn_by_prefix, tourn_folded
    CARDS_BY_EXACT, FAQ_ERRATA_FOLDED = cards_by_exact, faq_errata_folded
    with _FTS_LOCK:
        old_conn = _FTS_CONN
        _FTS_CONN = fts_conn
    if old_conn is not None:
        try:
            old_conn.close()
        except sqlite3.Error:
            pass
    app.state.items = ITEMS
    app.state.core_rules = CORE_RULES
    _LOADED_REALPATH = os.path.realpath(DATA)


def name_key(title):
    """Name key that ignores spaces, dashes and punctuation (e.g. '卡尔玛 - 圣灵之媒' == '卡尔玛 圣灵之媒')."""
    return _NAME_KEY_RE.sub("", title.casefold())


NEW_TEXT = re.compile(r"\[新文本[^\]]*\]")
_FTS_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()
_FTS_CONN = None
_LOADED_REALPATH = ""
_LAST_RELOAD_CHECK = 0.0
_RELOAD_CHECK_INTERVAL = 30.0
_build_indexes(DATA)


def maybe_reload_data(force=False):
    import time
    global _LAST_RELOAD_CHECK
    now = time.monotonic()
    if not force and (now - _LAST_RELOAD_CHECK) < _RELOAD_CHECK_INTERVAL:
        return False
    with _RELOAD_LOCK:
        now = time.monotonic()
        if not force and (now - _LAST_RELOAD_CHECK) < _RELOAD_CHECK_INTERVAL:
            return False
        _LAST_RELOAD_CHECK = now
        configured = Path(os.environ.get("RIFTREF_DATA_DIR", ROOT / "data"))
        target = os.path.realpath(configured)
        if not target or target == _LOADED_REALPATH or not os.path.isdir(target):
            return False
        try:
            _build_indexes(configured)
            return True
        except Exception:
            return False


@app.middleware("http")
async def _hot_reload_middleware(request, call_next):
    await asyncio.to_thread(maybe_reload_data)
    return await call_next(request)


def current_errata_text(card_title):
    """Latest errata text(s) for a card, taken from the entry's [新文本] part."""
    key = name_key(card_title)
    # shortcut: suffix match covers errata titled "英雄 - 称号" for cards titled just "称号"; upgrade to card ids if it misfires
    return [(NEW_TEXT.split(entry["text"], 1)[1].split("▲", 1)[0].strip(), entry)
            for name, entries in ERRATA_BY_NAME.items()
            if key and (name == key or (len(key) >= 3 and name.endswith(key)))
            for entry in entries]


def matches_card(item, card_name):
    needle = card_name.casefold().strip()
    if not needle:
        return False
    aliases = [item.get("title", ""), *item.get("aliases", [])]
    return any(needle == alias.casefold() for alias in aliases) or (
        needle == str(item.get("code", "")).casefold()
    )


def rank_rules(query, rule_number="", rules=None):
    query = query.casefold()
    number_match = _RULE_NUM_RE.search(rule_number or query)
    number = number_match.group().casefold() if number_match else ""
    if number:
        if rules is None or rules is CORE_RULES:
            ranked = [(100, item) for item in CORE_BY_CODE.get(number, ())]
            ranked.extend((60, item) for item in CORE_BY_PREFIX.get(number, ()))
            ranked.sort(key=lambda pair: (-pair[0], pair[1].get("code", "")))
            return ranked
        if rules is TOURNAMENT_RULES:
            ranked = [(100, item) for item in TOURN_BY_CODE.get(number, ())]
            ranked.extend((60, item) for item in TOURN_BY_PREFIX.get(number, ()))
            ranked.sort(key=lambda pair: (-pair[0], pair[1].get("code", "")))
            return ranked
    actions = [action for action in ACTION_CODES if action in query]
    terms = [t for t in _TERM_RE.findall(query) if t not in (*ACTION_CODES, "简述", "流程")]
    ranked = []
    if rules is None or rules is CORE_RULES:
        source_iter = CORE_FOLDED
    elif rules is TOURNAMENT_RULES:
        source_iter = TOURN_FOLDED
    else:
        source_iter = (
            (item, str(item.get("code", "")).casefold(), item.get("title", "").casefold(), item.get("text", "").casefold())
            for item in rules
        )
    for item, code, title, text in source_iter:
        if number:
            score = 100 if code == number else 60 if code.startswith(number + ".") else 0
        else:
            score = sum(35 for action, codes in ACTION_CODES.items()
                        if action in actions and code.startswith(codes))
            if rules is None and "打出" in actions and code in PLAY_STEPS:
                score += 100
            score += sum(8 for action in actions if action in title or action in text)
            score += sum(5 if term in title else 2 if term in text else 0 for term in terms)
        if score:
            ranked.append((score, item))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].get("code", "")))
    return ranked


def rank_site_index(query):
    query = query.casefold().strip()
    language = "en" if re.search(r"英文|英语|english", query) else (
        "zh-CN" if re.search(r"中文|汉语|chinese", query) else None)
    terms = re.findall(r"[a-z0-9.-]+|[\u4e00-\u9fff]{2,}", query)
    rulebook = False
    if "核心规则" in query or "core rules" in query:
        terms += ["core", "rules", "核心规则"]
        rulebook = True
    if "赛事规则" in query or "tournament rules" in query:
        terms += ["tournament", "rules", "赛事规则"]
        rulebook = True
    ranked = []
    for item in SITE_INDEX:
        if language and item.get("language") != language:
            continue
        title = (item.get("title", "") + " " + item.get("parentTitle", "")).casefold()
        text = item.get("text", "").casefold()
        score = sum(5 if term in title else 1 if term in text else 0 for term in terms)
        if score:
            ranked.append((score, item))
    # Patch notes share the rulebook's title words; the rulebook itself goes first.
    ranked.sort(key=lambda pair: (-pair[0], bool(pair[1].get("passage")),
                                  rulebook and pair[1].get("kind") != "Rule", pair[1].get("href", "")))
    return [item for _, item in ranked]


def pack(item):
    result = {
        "kind": item["kind"],
        "code": item.get("code", ""),
        "title": item.get("title", ""),
        "parentTitle": item.get("parentTitle", ""),
        "text": item.get("text", ""),
        "source_url": SITE + item.get("href", ""),
    }
    if item["kind"] == "Card":
        card = CARD_DETAILS.get(item.get("href", ""), {})
        types = card.get("cardTypes", [])
        result["card_types"] = types
        details = ["卡牌类型：" + ("、".join(types) if types else "资料缺失"),
                   card_domain_and_tags(card)]
        details.extend(f"{label}：{card.get(key) if card.get(key) not in (None, '') else '资料缺失'}"
                       for key, label in (("energy", "能量"), ("power", "力量"), ("might", "战力")))
        result["text"] = "\n".join(details) + "\n" + result["text"]
        errata = current_errata_text(item.get("title", ""))
        if errata:
            result["text"] += "\n【当前勘误文本（以此为准，卡面文字可能是旧文本）】\n" + "\n".join(
                f"{new}（来源：{entry['source_url'] if 'source_url' in entry else SITE + entry['href']}）"
                for new, entry in errata)
        elif card.get("hasErrata"):
            result["text"] += "\n【警告：卡牌标记有勘误，但资料库未找到勘误正文】"
    return result


def card_page_url(params, compress=False):
    """Build a /zh/cards/ link; compress=True uses the site's ?s=1.<base64url> format when shorter."""
    plain = SITE + "/zh/cards/?" + urlencode(params)
    if not compress:
        return plain
    packer = zlib.compressobj(9, zlib.DEFLATED, -15)
    raw = packer.compress(json.dumps([list(pair) for pair in params], ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")) + packer.flush()
    short = SITE + "/zh/cards/?s=1." + base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return short if len(short) < len(plain) else plain


@app.get("/v1/health")
def health():
    return {"status": "ok", "items": len(ITEMS), "core_rules": len(CORE_RULES),
            "tournament_rules": len(TOURNAMENT_RULES)}


@app.get("/v1/search")
def search(
    q: str = Query(default="", max_length=300, description="关键词、场景或卡牌名"),
    kind: str | None = Query(default=None, description="rule, tournament_rule, faq, errata, card, case"),
    card_name: str = Query(default="", max_length=100, description="卡牌中文名、英文名或编号"),
    rule_number: str = Query(default="", max_length=30, description="规则编号，如 349"),
    domains: str = Query(default="", max_length=100),
    card_type: str = Query(default="", max_length=30),
    offset: int = Query(default=0, ge=0, le=5000),
    limit: int = Query(default=6, ge=1, le=10),
):
    q = q.strip()
    card_name = card_name.strip()
    category = kind.casefold().strip() if kind else ""
    if not q and not card_name and not rule_number and not domains and not card_type:
        raise HTTPException(status_code=422, detail="provide q, card_name, or rule_number")
    if category and category not in {*KINDS, "case", "site_index", "card_search_page"}:
        raise HTTPException(status_code=422, detail="unsupported kind")
    if category == "card_search_page":
        if domains or card_type:
            allowed = set(filter(None, domains.split(",")))
            known = {"Fury", "Calm", "Mind", "Body", "Chaos", "Order", "Colorless"}
            if not allowed <= known or card_type not in ("", "Unit", "Spell", "Gear", "Legend", "Rune", "Battlefield"):
                raise HTTPException(status_code=422, detail="invalid domain or card type")
            groups = [[term.strip() for term in group.split("|") if term.strip()]
                      for group in q.split("&") if group.strip()]
            if any(not group for group in groups):
                raise HTTPException(status_code=422, detail="empty keyword group")
            clauses = []
            if allowed:
                clauses.append("(" + " OR ".join(f"domain:{value}" for value in sorted(allowed)) + ")")
                clauses.extend(f"-domain:{value}" for value in sorted(known - allowed))
            if card_type:
                clauses.append("type:" + card_type)
            for group in groups:
                clauses.append("(" + " OR ".join("text:" + json.dumps(term, ensure_ascii=False)
                                                 for term in group) + ")")
            syntax = " ".join(clauses)
            type_names = {"Unit": "单位", "Spell": "法术", "Gear": "装备", "Legend": "传奇",
                          "Rune": "符文", "Battlefield": "战场"}
            matches = []
            seen_titles = set()
            for item in CARDS:
                card = CARD_DETAILS.get(item.get("href", ""), {})
                if allowed and (not card.get("domains") or not set(card["domains"]) <= allowed):
                    continue
                if card_type and not any(card_type == value or type_names[card_type] in value
                                         for value in card.get("cardTypes", [])):
                    continue
                text = "\n".join((card.get("abilityText", ""), card.get("englishAbilityText", ""))).casefold()
                if not all(any(term.casefold() in text for term in group) for group in groups):
                    continue
                title = item["title"]
                if title not in seen_titles:
                    seen_titles.add(title)
                    matches.append(item)
            page = {"kind": "CardSearch", "code": "", "title": "卡牌筛选结果",
                    "parentTitle": "", "text": f"筛选条件：{syntax}；去重候选共 {len(matches)} 张。"
                    f"本批从第 {offset + 1} 条开始；候选需核对效果是否满足问题及最新勘误。",
                    "source_url": card_page_url([("q", syntax)], compress=True)}
            return {"query": q, "kind": category,
                    "results": [page, *[pack(item) for item in matches[offset:offset + max(0, limit - 1)]]]}
        if not q:
            raise HTTPException(status_code=422, detail="provide a site card search query")
        return {"query": q, "kind": category, "results": [{
            "kind": "CardSearch", "code": "", "title": "卡牌筛选结果",
            "parentTitle": "", "text": "站内搜索条件：" + q + "；结果需逐张核对效果和勘误。",
            "source_url": card_page_url([("q", q)], compress=True),
        }]}
    if category == "case":
        return {"query": q, "kind": category, "results": [], "note": "独立判例资料尚未收录"}
    if category == "site_index":
        return {"query": q, "kind": category,
                "results": [pack(item) for item in rank_site_index(q or card_name)[:limit]]}

    results = []
    if category in ("", "card"):
        needle = card_name or q
        needle_cf = needle.casefold().strip()
        exact = list(CARDS_BY_EXACT.get(needle_cf, ())) if needle_cf else []
        if category == "card" and needle in ("头", "传奇头", "传奇牌", "传奇"):
            exact = [item for item in CARDS if "传奇" in
                     CARD_DETAILS.get(item.get("href", ""), {}).get("cardTypes", [])]
        if not exact and category == "card" and needle:
            mentions = list(find_legend_mentions(needle, CATALOG, CHAMPION_TAGS))
            if mentions and mentions[0][0].casefold() == needle_cf:
                ids = {card["id"] for card in mentions[0][1]}
                exact = [item for item in CARDS if CARD_DETAILS.get(item.get("href", ""), {}).get("id") in ids]
        if not exact and category == "card" and needle_cf:
            tags = CHAMPION_TAGS.get(needle_cf, {needle_cf})
            if tags:
                tagged = [item for item in CARDS if tags.intersection(
                    tag.casefold() for tag in CARD_DETAILS.get(item.get("href", ""), {}).get("tags", []))]
                distinct = {}
                for item in tagged:
                    distinct.setdefault(item["title"], item)
                exact = list(distinct.values())
        if not exact and needle_cf:
            exact = [item for item in CARDS
                     if needle_cf in item.get("title", "").casefold()
                     or needle_cf == str(item.get("code", "")).casefold()]
        if not exact and category == "card" and needle:
            suggestions = homophone_candidates(needle.strip(), HOMOPHONE_INDEX)
            if suggestions:
                names = {card["name"] for card in suggestions[0][2]}
                exact = [{**item, "text": "【同音错字候选，未确认卡名；请用户确认后再裁定】\n" + item.get("text", "")}
                         for item in CARDS if item.get("title") in names]
        results.extend(exact[:limit])

    if category in ("", "errata", "faq") and card_name:
        related_kinds = (KINDS[category],) if category else ("Errata", "FAQ")
        matching_cards = [card for card in CARDS if matches_card(card, card_name)
                          or name_key(card_name) == name_key(card.get("title", ""))]
        needles = [card_name.casefold()]
        for card in matching_cards:
            needles.extend(alias.casefold() for alias in [card.get("title", ""), *card.get("aliases", [])])
        # Normalize punctuation only for complete, identified card names. A short
        # champion name must not match every card or FAQ containing that character.
        normalized_names = {name_key(alias) for card in matching_cards
                            for alias in [card.get("title", ""), *card.get("aliases", [])]
                            if len(name_key(alias)) >= 2}
        for item, item_kind, content_cf in FAQ_ERRATA_FOLDED:
            if item_kind in related_kinds and (
                any(needle and needle in content_cf for needle in needles)
                or any(name in RELATED_NAME_TEXT[id(item)] for name in normalized_names)
            ):
                results.append(item)

    if category == "tournament_rule":
        results.extend(item for _, item in rank_rules(q, rule_number, TOURNAMENT_RULES)[:limit])
    elif category == "rule" or (category == "" and (
        rule_number or re.search(r"(?<!\d)\d{3}(?:\.\d+)+", q)
        or re.search(r"打出|结算|核心规则|规则", q)
    )):
        results.extend(item for _, item in rank_rules(q, rule_number)[:limit])
    elif category in ("faq", "errata"):
        kind_value = KINDS[category]
        terms = _TERM_RE.findall(q.casefold())
        matches = []
        for item in _fts_candidates(kind_value, terms):
            folded = ITEM_FOLDED.get(id(item))
            if folded is not None:
                title, text = folded
            else:
                title = (item.get("title", "") + " " + item.get("parentTitle", "")).casefold()
                text = item.get("text", "").casefold()
            score = sum(5 if term in title else 2 if term in text else 0 for term in terms)
            if score:
                matches.append((score, item))
        matches.sort(key=lambda pair: (-pair[0], pair[1].get("href", "")))
        results.extend(item for _, item in matches[:limit])
    elif category == "card" and not results and q:
        needle = q.casefold()
        results.extend(item for item in CARDS
                       if needle in item.get("title", "").casefold()
                       or needle == str(item.get("code", "")).casefold()
                       or (not card_name and needle in item.get("text", "").casefold()))

    unique = []
    seen = set()
    for item in results:
        identity = item.get("href") or (item.get("kind"), item.get("code"), item.get("title"))
        if identity not in seen:
            seen.add(identity)
            unique.append(item)
    return {
        "query": q,
        "kind": category or "all",
        "results": [pack(item) for item in unique[:limit]],
    }
