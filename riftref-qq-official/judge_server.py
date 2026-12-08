#!/usr/bin/env python3
"""Standalone local RiftRef Judge HTTP service (127.0.0.1:8092).

Decouples the shared rules-judging engine from the QQ official gateway process
so gateway restarts or errors never impact OneBot or other local clients.
"""
import asyncio
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import card_mentions
import referee
import riftsearch
from model_router import ModelRouter
from referee import INITIAL_EVIDENCE_LIMIT, Judge, retrieve_multi_source_evidence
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
_last_data_check = 0.0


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
    _last_data_check = now
    try:
        if riftsearch.reload_if_changed():
            card_mentions.reload_if_changed()
            if hasattr(referee, '_CORE_RULEBOOK_TEXT'):
                referee._CORE_RULEBOOK_TEXT = None
            return True
    except Exception as error:
        LOG.warning('资料热重载异常，继续使用当前版本: %s', type(error).__name__)
    return False


async def create_app():
    creds = load_credentials()
    concurrency = max(1, int(os.getenv('JUDGE_CONCURRENCY', '2')))
    gate = asyncio.Semaphore(concurrency)
    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=240))
    entries = riftsearch.SOURCE_DATA
    rule_index = RuleExcerptIndex(entries)

    async def on_cleanup(_app):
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
            'rules_fts_count': len(rule_index),
        }, status=200 if model_ready else 503)

    async def handle_judge(request):
        try:
            body = await request.json()
        except Exception:
            return web.json_response({'error': 'invalid json'}, status=400)
        question = str(body.get('question') or '').strip()
        if not question:
            return web.json_response({'error': 'empty question'}, status=400)
        maybe_reload_data()
        model_router = ModelRouter(
            creds.get('LLM_MODEL', ''),
            creds.get('LLM_FALLBACK_MODELS', ''),
            reasoning_effort=creds.get('LLM_REASONING_EFFORT') or None,
            reasoning_effort_policies=creds.get('LLM_REASONING_EFFORT_POLICIES') or None,
        )
        try:
            async with gate:
                judge = Judge(
                    entries,
                    session,
                    creds.get('LLM_BASE_URL', ''),
                    creds.get('LLM_API_KEY', ''),
                    creds.get('LLM_MODEL', ''),
                    search_tool=riftsearch.search,
                    router=model_router,
                )
                resolved_names = []
                for mention in card_mentions.resolve_mentions(question):
                    for cand in (mention.get('candidates') or [])[:2]:
                        name = cand.get('title') or cand.get('name') or ''
                        if name and name not in resolved_names:
                            resolved_names.append(name)
                search_query = question + (' ' + ' '.join(resolved_names) if resolved_names else '')
                evidence = await asyncio.to_thread(
                    retrieve_multi_source_evidence,
                    search_query,
                    total_limit=INITIAL_EVIDENCE_LIMIT,
                    search_tool=riftsearch.search,
                )
                # Second-pass routing using BOTH question and retrieved card texts
                routed_cards = route_mechanism_cards(question, evidence=evidence, max_cards=3)
                pinned_rules = extra_rule_numbers(routed_cards)
                adjacent_rules = rule_index.retrieve(
                    question,
                    evidence=evidence,
                    pinned_rules=pinned_rules,
                    top_k=6,
                )
                mech_block = format_mechanism_block(routed_cards)
                rules_block = format_rule_excerpts(adjacent_rules)
                prefix = '\n\n'.join(b for b in (mech_block, rules_block, RIFTBOUND_VS_MTG_CORE_TABLE) if b)
                prompt_q = (prefix + '\n\n问题：' + question) if prefix else question
                ans = await asyncio.wait_for(
                    judge.reply(prompt_q, initial_evidence=evidence),
                    timeout=220,
                )
            if ans is None:
                return web.json_response({'error': 'empty answer'}, status=502)
            if hasattr(ans, 'body'):
                sources = getattr(ans, 'references', None) or getattr(ans, 'sources', None) or []
                text = format_ruling_answer(ans.body, sources, max_sources=4, include_sources=True)
            else:
                text = str(ans)
            return web.json_response({
                'text': text,
                'type': type(ans).__name__,
                'effort': model_router.reasoning_effort_for(model_router.current_model, 'reply'),
                'mechanism_cards': [c['id'] for c in routed_cards],
                'adjacent_rules': [num for num, _ in adjacent_rules],
            })
        except asyncio.TimeoutError:
            LOG.warning('judge 请求超时 (220s)')
            return web.json_response({'error': 'timeout'}, status=504)
        except Exception as error:
            LOG.warning('judge 请求异常: %s', type(error).__name__)
            return web.json_response({'error': type(error).__name__}, status=502)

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
