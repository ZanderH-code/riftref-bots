#!/usr/bin/env python3
"""Standalone local RiftRef Judge HTTP service (127.0.0.1:8092).

Decouples the shared rules-judging engine from the QQ official gateway process
so gateway restarts or errors never impact OneBot or other local clients.
"""
import asyncio
from collections import OrderedDict
import logging
import os
import re
import threading
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import card_mentions
import referee
import riftsearch
from model_router import ModelRouter
from referee import INITIAL_EVIDENCE_LIMIT, Judge, retrieve_multi_source_evidence
from riftref_core.followup import clean_context, format_context
from riftref_core.format_utils import format_ruling_answer
from riftref_core.mechanism_router import (
    _CARDS as MECHANISM_CARDS,
    RIFTBOUND_VS_MTG_CORE_TABLE,
    extra_rule_numbers,
    format_mechanism_block,
    route_mechanism_cards,
)
from riftref_core.rule_excerpt_index import RuleExcerptIndex, format_rule_excerpts

logging.basicConfig(level=logging.INFO, format='%(levelname)s:%(name)s:%(message)s')
LOG = logging.getLogger('riftref.judge')

ROOT = Path(__file__).resolve().parent
DATA_CHECK_INTERVAL = 30.0
ANSWER_CACHE_TTL = float(os.getenv('JUDGE_CACHE_TTL', '1800'))
ANSWER_CACHE_MAX = int(os.getenv('JUDGE_CACHE_MAX', '256'))
CONTEXT_EVIDENCE_LIMIT = 8
RULING_TIMEOUT_SECONDS = 220.0
_last_data_check = 0.0
_reload_lock = threading.Lock()
_WS_RE = re.compile(r'\s+')


def _normalize_cache_key(question: str, revision: str | None, context=()) -> tuple[str, str]:
    text = '\n'.join([question] + [f"{item['question']}\n{item['answer']}" for item in context])
    return (str(revision or ''), _WS_RE.sub(' ', text.strip()))


def _load_env_file(path):
    values = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_credentials():
    creds = _load_env_file(Path.home() / '.config' / 'riftref-qq-official' / 'model.env')
    creds.update(_load_env_file(ROOT / '.env'))
    for key in (
        'LLM_BASE_URL', 'LLM_API_KEY', 'LLM_MODEL', 'LLM_FALLBACK_MODELS',
        'LLM_REASONING_EFFORT', 'LLM_REASONING_EFFORT_POLICIES',
    ):
        if key in os.environ:
            creds[key] = os.environ[key]
    return creds


def maybe_reload_data(force=False):
    global _last_data_check
    now = time.monotonic()
    if not force and (now - _last_data_check) < DATA_CHECK_INTERVAL:
        return False
    with _reload_lock:
        now = time.monotonic()
        if not force and (now - _last_data_check) < DATA_CHECK_INTERVAL:
            return False
        _last_data_check = now
        try:
            if riftsearch.reload_if_changed():
                card_mentions.reload_if_changed()
                if hasattr(referee, '_CORE_RULEBOOK_TEXT'):
                    referee._CORE_RULEBOOK_TEXT = None
                if hasattr(referee, '_RETRIEVE_CARD_CACHE'):
                    referee._RETRIEVE_CARD_CACHE.clear()
                return True
        except Exception as error:
            LOG.warning('资料热重载异常，继续使用当前版本: %s', type(error).__name__)
        return False


async def create_app():
    creds = load_credentials()
    concurrency = max(1, int(os.getenv('JUDGE_CONCURRENCY', '4')))
    gate = asyncio.Semaphore(concurrency)
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=240))
    entries = riftsearch.SOURCE_DATA
    state = {
        'rule_index': RuleExcerptIndex(riftsearch.DATA.get('items', [])),
    }
    answer_cache: OrderedDict[tuple[str, str], tuple[float, dict]] = OrderedDict()
    inflight: dict[tuple[str, str], tuple[asyncio.Future, float]] = {}
    base_model = creds.get('LLM_MODEL', '')
    fallback_models = creds.get('LLM_FALLBACK_MODELS', '')
    reasoning_effort = creds.get('LLM_REASONING_EFFORT') or None
    reasoning_policies = creds.get('LLM_REASONING_EFFORT_POLICIES') or None

    def _retrieve(question: str):
        resolved_names = []
        for mention in card_mentions.resolve_mentions(question):
            for cand in (mention.get('candidates') or [])[:2]:
                name = cand.get('title') or cand.get('name') or ''
                if name and name not in resolved_names:
                    resolved_names.append(name)
        search_query = question + (' ' + ' '.join(resolved_names) if resolved_names else '')
        evidence = retrieve_multi_source_evidence(
            search_query,
            total_limit=INITIAL_EVIDENCE_LIMIT,
            search_tool=riftsearch.search,
        )
        return evidence, route_mechanism_cards(question, evidence=evidence, max_cards=3)

    def _check_reload_and_prepare(question: str, context):
        if maybe_reload_data():
            state['rule_index'] = RuleExcerptIndex(riftsearch.DATA.get('items', []))
        evidence, routed_cards = _retrieve(question)
        # A follow-up may omit its cards. Earlier questions only add material:
        # they never displace what the question itself retrieved.
        for item in reversed(context):
            earlier_evidence, earlier_cards = _retrieve(item['question'])
            known = {(entry.get('kind'), entry.get('title')) for entry in evidence}
            evidence = evidence + [entry for entry in earlier_evidence
                                   if (entry.get('kind'), entry.get('title')) not in known][:CONTEXT_EVIDENCE_LIMIT]
            routed_cards = (routed_cards + [card for card in earlier_cards if card not in routed_cards])[:3]
        adjacent_rules = state['rule_index'].retrieve(
            question,
            evidence=evidence,
            pinned_rules=extra_rule_numbers(routed_cards),
            top_k=6,
        )
        mech_block = format_mechanism_block(routed_cards)
        rules_block = format_rule_excerpts(adjacent_rules)
        prefix = '\n\n'.join(b for b in (mech_block, rules_block, RIFTBOUND_VS_MTG_CORE_TABLE,
                                         format_context(context)) if b)
        return evidence, routed_cards, adjacent_rules, prefix

    async def on_cleanup(_app):
        state['rule_index'].close()
        await session.close()

    async def handle_health(_request):
        model_ready = bool(creds.get('LLM_BASE_URL') and creds.get('LLM_MODEL'))
        return web.json_response({
            'status': 'ok' if model_ready else 'degraded',
            'model_ready': model_ready,
            'revision': riftsearch.DATA_SOURCE.get('revision'),
            'model': creds.get('LLM_MODEL', ''),
            'effort': creds.get('LLM_REASONING_EFFORT', ''),
            'mechanism_cards': len(MECHANISM_CARDS),
            'rules_fts_count': len(state['rule_index']),
            'cache_entries': len(answer_cache),
        }, status=200 if model_ready else 503)

    async def _compute_ruling(question: str, context, timeout):
        # Retrieval and waiting for a slot count too, so the judge stops before its client gives up.
        async with asyncio.timeout(timeout):
            return await _rule(question, context)

    async def _rule(question: str, context):
        evidence, routed_cards, adjacent_rules, prefix = await asyncio.to_thread(
            _check_reload_and_prepare, question, context
        )
        model_router = ModelRouter(
            base_model,
            fallback_models,
            reasoning_effort=reasoning_effort,
            reasoning_effort_policies=reasoning_policies,
        )
        judge = Judge(
            entries,
            session,
            creds.get('LLM_BASE_URL', ''),
            creds.get('LLM_API_KEY', ''),
            base_model,
            search_tool=riftsearch.search,
            router=model_router,
        )
        async with gate:
            ans = await judge.reply(question, initial_evidence=evidence, context_prefix=prefix)
        if ans is None:
            return None, 502, 'empty answer'
        if hasattr(ans, 'body'):
            sources = getattr(ans, 'references', None) or getattr(ans, 'sources', None) or []
            text = format_ruling_answer(ans.body, sources, max_sources=4, include_sources=True)
        else:
            text = str(ans)
        payload = {
            'text': text,
            'type': type(ans).__name__,
            # Structured form for clients that render their own citations.
            'body': getattr(ans, 'body', text),
            'references': list(getattr(ans, 'references', None) or ()),
            # False for failure notices and raw material; those are never cached.
            'ruling': getattr(ans, 'ruling', False),
            'failure': model_router.failure_fields(),
            'effort': model_router.reasoning_effort_for(model_router.current_model, 'reply'),
            'mechanism_cards': [c['id'] for c in routed_cards],
            'adjacent_rules': [num for num, _ in adjacent_rules],
        }
        return payload, 200, ''

    async def handle_judge(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({'error': 'invalid json'}, status=400)
        question = str(body.get('question') or '').strip()
        if not question:
            return web.json_response({'error': 'empty question'}, status=400)
        no_cache = bool(body.get('no_cache'))
        context = clean_context(body.get('context'))
        timeout = body.get('timeout')
        timeout = (min(RULING_TIMEOUT_SECONDS, max(1.0, float(timeout)))
                   if isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
                   else RULING_TIMEOUT_SECONDS)
        rev = riftsearch.DATA_SOURCE.get('revision')
        cache_key = _normalize_cache_key(question, rev, context)
        now = time.monotonic()
        if not no_cache and ANSWER_CACHE_TTL > 0:
            hit = answer_cache.get(cache_key)
            if hit is not None:
                expires_at, cached_payload = hit
                if expires_at > now:
                    answer_cache.move_to_end(cache_key)
                    return web.json_response({**cached_payload, 'cached': True})
                answer_cache.pop(cache_key, None)

        # Join an identical request only if it will not be cut off much earlier than this one.
        existing_future, existing_deadline = (inflight.get(cache_key) if not no_cache else None) or (None, 0.0)
        if existing_future is not None and existing_deadline >= now + timeout - 30:
            try:
                payload, status, err = await asyncio.shield(existing_future)
                if status == 200 and payload is not None:
                    return web.json_response({**payload, 'deduped': True})
                return web.json_response({'error': err or 'failed'}, status=status)
            except asyncio.TimeoutError:
                return web.json_response({'error': 'timeout'}, status=504)
            except Exception as error:
                return web.json_response({'error': type(error).__name__}, status=502)

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        if not no_cache:
            inflight[cache_key] = (fut, now + timeout)
        try:
            payload, status, err = await _compute_ruling(question, context, timeout)
            if status == 200 and payload is not None and not no_cache and ANSWER_CACHE_TTL > 0:
                if payload['ruling']:
                    cur_key = _normalize_cache_key(question, riftsearch.DATA_SOURCE.get('revision'), context)
                    answer_cache[cur_key] = (time.monotonic() + ANSWER_CACHE_TTL, payload)
                    answer_cache.move_to_end(cur_key)
                    while len(answer_cache) > ANSWER_CACHE_MAX:
                        answer_cache.popitem(last=False)
            if not fut.done():
                fut.set_result((payload, status, err))
            if status != 200 or payload is None:
                return web.json_response({'error': err or 'empty answer'}, status=status)
            return web.json_response(payload)
        except asyncio.TimeoutError:
            LOG.warning('judge 请求超时 (%.0fs)', timeout)
            if not fut.done():
                fut.set_result((None, 504, 'timeout'))
            return web.json_response({'error': 'timeout'}, status=504)
        except Exception as error:
            LOG.warning('judge 请求异常: %s', type(error).__name__)
            if not fut.done():
                fut.set_result((None, 502, type(error).__name__))
            return web.json_response({'error': type(error).__name__}, status=502)
        finally:
            if not fut.done():
                fut.set_result((None, 502, 'cancelled'))
            if not no_cache and inflight.get(cache_key, (None,))[0] is fut:
                inflight.pop(cache_key, None)

    app = web.Application()
    app.on_cleanup.append(on_cleanup)
    app.router.add_get('/v1/health', handle_health)
    app.router.add_post('/v1/judge', handle_judge)
    return app


def main():
    host = os.getenv('JUDGE_HOST', '127.0.0.1')
    port = int(os.getenv('JUDGE_PORT', '8092'))
    LOG.info('启动独立 RiftRef Judge 服务: http://%s:%d (data=%s)',
             host, port, riftsearch.DATA_SOURCE.get('revision'))
    web.run_app(create_app(), host=host, port=port, access_log=None, print=None)


if __name__ == '__main__':
    main()
