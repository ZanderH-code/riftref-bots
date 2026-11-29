"""Evaluate rule-only and semantic card-mention extraction on the labeled set."""
import asyncio
import json
import math
import statistics
import sys
import time
from pathlib import Path

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from card_mentions import (resolve_mentions, can_skip_semantic_recognition,
                           is_strong_card_position, looks_like_unknown_card_name)
from card_semantics import merge_semantic_mentions, normalize_card_name
from qqbot import load_model_config
from referee import Judge
from riftsearch import DATA

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / 'tests' / 'card-mention-evaluation.json'
REPORT_DIR = ROOT / 'reports'


def canonical_forms(card):
    return {normalize_card_name(card.get(key, '')) for key in
            ('localizedBaseName', 'name', 'title', 'publicCode', 'code') if card.get(key)}


def score(mentions, expected, clarifications=()):
    expected_norm = {normalize_card_name(name) for name in expected}
    clarification_spans = {normalize_card_name(item['span']) for item in clarifications}
    matched = set()
    false_positive = 0
    for mention in mentions:
        if (normalize_card_name(mention.get('mention', '')) in clarification_spans and
                mention.get('status') in ('unknown', 'ambiguous')):
            continue
        candidates = mention.get('candidates') or []
        # Candidate-free unknowns are scored separately as clarification events;
        # they do not predict a catalog identity.
        if not candidates:
            continue
        forms = set().union(*(canonical_forms(card) for card in candidates))
        hit = expected_norm & forms
        if hit:
            matched.update(hit)
        else:
            false_positive += 1
    false_negative = len(expected_norm - matched)
    return {'tp': len(matched), 'fp': false_positive, 'fn': false_negative}


def blocks_for_confirmation(question, mention):
    candidates = [c for c in mention.get('candidates', []) if c.get('title') and c.get('code')]
    status = mention.get('status')
    return bool(status == 'ambiguous' or (status == 'unknown' and
                (candidates or mention.get('semantic_card_mention') or
                 (is_strong_card_position(question, mention.get('mention', '')) and
                  looks_like_unknown_card_name(mention.get('mention', ''))))))


def false_interruption(question, mentions, expected, clarifications=()):
    """Count ordinary questions incorrectly blocked for card confirmation."""
    if expected or clarifications:
        return 0
    return int(any(blocks_for_confirmation(question, mention) for mention in mentions))


def score_clarifications(question, mentions, expected):
    """Score each annotated span; candidate confirmation requires all gold choices."""
    correct = 0
    for gold in expected:
        for mention in mentions:
            if normalize_card_name(mention.get('mention', '')) != normalize_card_name(gold['span']):
                continue
            if not blocks_for_confirmation(question, mention):
                continue
            candidates = [c for c in mention.get('candidates', []) if c.get('title') and c.get('code')]
            if gold['kind'] == 'unknown' and mention.get('status') == 'unknown' and not candidates:
                correct += 1
                break
            if gold['kind'] == 'ambiguous_prefix' and mention.get('status') in ('unknown', 'ambiguous'):
                forms = set().union(*(canonical_forms(card) for card in candidates))
                if {normalize_card_name(name) for name in gold['candidates']} <= forms:
                    correct += 1
                    break
    return {'correct': correct, 'total': len(expected)}


def evaluate_case(row, mentions):
    clarifications = row.get('expected_clarifications', [])
    return {'metrics': score(mentions, row['expected_cards'], clarifications),
            'clarifications': score_clarifications(row['question'], mentions, clarifications),
            'clarifications_by_kind': {
                kind: score_clarifications(row['question'], mentions,
                                           [item for item in clarifications if item['kind'] == kind])
                for kind in {item['kind'] for item in clarifications}
            },
            'false_interruption': false_interruption(row['question'], mentions,
                                                     row['expected_cards'], clarifications)}


def clarification_totals(results):
    totals = {key: sum(item['clarifications'][key] for item in results)
              for key in ('correct', 'total')}
    totals['accuracy'] = (totals['correct'] / totals['total'] if totals['total'] else None)
    return totals


def clarification_totals_by_kind(results):
    kinds = {'unknown', 'ambiguous_prefix'} | {
        kind for item in results for kind in item['clarifications_by_kind']
    }
    return {
        kind: clarification_totals([
            {'clarifications': item['clarifications_by_kind'].get(kind, {'correct': 0, 'total': 0})}
            for item in results
        ])
        for kind in sorted(kinds)
    }


def ideal_semantic(row, local):
    expected = row['expected_mentions']
    gold_names = {normalize_card_name(name) for name in row['expected_cards']}
    gold_spans = {normalize_card_name(item['span']) for item in row.get('expected_clarifications', [])}
    ordinary = []
    for mention in local:
        forms = set().union(*(canonical_forms(card) for card in mention.get('candidates', []))) \
            if mention.get('candidates') else {normalize_card_name(mention.get('mention', ''))}
        if not gold_names.intersection(forms) and normalize_card_name(mention['mention']) not in gold_spans:
            ordinary.append(mention['mention'])
    return {'mentions': expected, 'ordinary_spans': list(dict.fromkeys(ordinary))}


def percentile(values, percentage):
    ordered = sorted(values)
    if not ordered:
        return 0
    return ordered[max(0, math.ceil(percentage * len(ordered)) - 1)]


async def evaluate_real(rows, config):
    results = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=14)) as session:
        judge = Judge([], session, config['LLM_BASE_URL'], config.get('LLM_API_KEY', ''),
                      config['LLM_MODEL'])
        for row in rows:
            local = resolve_mentions(row['question'])
            old_skip = can_skip_semantic_recognition(local)
            if can_skip_semantic_recognition(local, row['question']):
                local_eval = evaluate_case(row, local)
                results.append({'id': row['id'], 'label': row['label'],
                                'expected_cards': row['expected_cards'],
                                **local_eval, 'old_strategy_metrics': local_eval,
                                'old_strategy_requested': not old_skip,
                                'elapsed_ms': 0.0, 'fallback_reason': None,
                                'semantic_status': 'skipped', 'skip_reason': 'all_rule_mentions_exact_no_residual_position',
                                'request_metrics': {}})
                continue
            start = time.monotonic()
            failure = ''
            semantic_status = 'ok'
            try:
                semantic = await asyncio.wait_for(
                    judge.identify_card_mentions(row['question']), timeout=12.5)
                merged = merge_semantic_mentions(row['question'], local, semantic, DATA['cards'])
            except asyncio.TimeoutError:
                failure = 'timeout'
                semantic_status = 'fallback'
                merged = local
            except Exception as error:
                failure = ('invalid_response' if isinstance(error, (ValueError, KeyError, TypeError))
                           else 'request_error')
                semantic_status = 'fallback'
                merged = local
            elapsed = round((time.monotonic() - start) * 1000, 1)
            new_eval = evaluate_case(row, merged)
            old_eval = evaluate_case(row, local if old_skip else merged)
            results.append({'id': row['id'], 'label': row['label'],
                            'expected_cards': row['expected_cards'],
                            **new_eval, 'old_strategy_metrics': old_eval,
                            'old_strategy_requested': not old_skip,
                            'elapsed_ms': elapsed, 'fallback_reason': failure or None,
                            'semantic_status': semantic_status,
                            'request_metrics': dict(judge.last_semantic_request_metrics)})
    return results


async def main():
    rows = json.loads(DATASET.read_text(encoding='utf-8'))
    if len(rows) < 80:
        raise SystemExit('labeled set must contain at least 80 cases')
    config = load_model_config()
    if not config.get('LLM_BASE_URL') or not config.get('LLM_MODEL'):
        raise SystemExit('model configuration is unavailable; values are not displayed')

    rule_results = []
    ideal_results = []
    for row in rows:
        local = resolve_mentions(row['question'])
        rule_results.append({'id': row['id'], **evaluate_case(row, local)})
        merged = merge_semantic_mentions(row['question'], local,
                                         ideal_semantic(row, local), DATA['cards'])
        ideal_results.append({'id': row['id'], **evaluate_case(row, merged)})

    real_results = await evaluate_real(rows, config)
    def totals(results):
        return {key: sum(item['metrics'][key] if 'metrics' in item else item[key]
                         for item in results) for key in ('tp', 'fp', 'fn')}
    requested_results = [item for item in real_results if item['semantic_status'] != 'skipped']
    old_requested = sum(item['old_strategy_requested'] for item in real_results)
    old_strategy_metrics = [item['old_strategy_metrics']['metrics'] for item in real_results]
    old_strategy_totals = {key: sum(metric[key] for metric in old_strategy_metrics)
                            for key in ('tp', 'fp', 'fn')}
    durations = [item['elapsed_ms'] for item in requested_results]
    prompt_lengths = [item['request_metrics'].get('prompt_chars', 0)
                      for item in requested_results]
    summary = {
        'case_count': len(rows),
        'rule_only': totals(rule_results),
        'rule_plus_ideal_semantics': totals(ideal_results),
        'rule_plus_real_model': totals(real_results),
        'clarification_accuracy': {
            'rule_only': clarification_totals(rule_results),
            'rule_plus_ideal_semantics': clarification_totals(ideal_results),
            'rule_plus_real_model': clarification_totals(real_results),
        },
        'clarification_accuracy_by_kind': {
            'rule_only': clarification_totals_by_kind(rule_results),
            'rule_plus_ideal_semantics': clarification_totals_by_kind(ideal_results),
            'rule_plus_real_model': clarification_totals_by_kind(real_results),
        },
        'false_interruptions': {
            'rule_only': sum(item['false_interruption'] for item in rule_results),
            'rule_plus_ideal_semantics': sum(item['false_interruption'] for item in ideal_results),
            'rule_plus_real_model': sum(item['false_interruption'] for item in real_results),
        },
        'semantic_skip_policy_comparison': {
            'old_policy': {'request_count': old_requested,
                           'skip_count': len(rows) - old_requested,
                           **old_strategy_totals},
            'new_policy': {'request_count': len(requested_results),
                           'skip_count': len(rows) - len(requested_results),
                           **totals(real_results)},
        },
        'real_model_latency_ms': {
            'request_count': len(requested_results),
            'skipped_count': len(real_results) - len(requested_results),
            'p50': round(statistics.median(durations), 1) if durations else 0,
            'p95': round(percentile(durations, 0.95), 1),
            'max': max(durations, default=0),
            'timeout_count': sum(item['fallback_reason'] == 'timeout' for item in requested_results),
            'fallback_count': sum(bool(item['fallback_reason']) for item in requested_results),
        },
        'request_shape': {
            'prompt_chars_p50': round(statistics.median(prompt_lengths), 1) if prompt_lengths else 0,
            'prompt_chars_max': max(prompt_lengths, default=0),
            'max_output_tokens': 256,
        },
        'cases': real_results,
    }
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / 'card-mention-evaluation.json').write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    markdown = [
        '# Card mention semantic evaluation', '',
        f"人工标注题数：{len(rows)}。真实模型识别结论只用于错误率评估，不代表规则裁定。", '',
        '| 方法 | TP | 误报 FP | 漏报 FN |', '|---|---:|---:|---:|',
        f"| 纯规则层 | {summary['rule_only']['tp']} | {summary['rule_only']['fp']} | {summary['rule_only']['fn']} |",
        f"| 规则层 + 理想语义输出（mock） | {summary['rule_plus_ideal_semantics']['tp']} | {summary['rule_plus_ideal_semantics']['fp']} | {summary['rule_plus_ideal_semantics']['fn']} |",
        f"| 规则层 + 真实模型 | {summary['rule_plus_real_model']['tp']} | {summary['rule_plus_real_model']['fp']} | {summary['rule_plus_real_model']['fn']} |", '',
        '卡库内身份以 TP/FP/FN 计数；追问以标注片段为单位，歧义前缀须提供全部标注候选，未知名称须实际触发追问。', '',
        '| 方法 | 追问正确数 | 追问总数 | 准确率 |', '|---|---:|---:|---:|',
        *[f"| {name} | {values['correct']} | {values['total']} | "
          f"{values['accuracy']:.1%} |" if values['accuracy'] is not None else
          f"| {name} | {values['correct']} | {values['total']} | N/A |"
          for name, values in summary['clarification_accuracy'].items()], '',
        '| 方法 | 追问类型 | 正确数 | 总数 | 准确率 |', '|---|---|---:|---:|---:|',
        *[f"| {name} | {kind} | {values['correct']} | {values['total']} | "
          f"{values['accuracy']:.1%} |" if values['accuracy'] is not None else
          f"| {name} | {kind} | {values['correct']} | {values['total']} | N/A |"
          for name, kinds in summary['clarification_accuracy_by_kind'].items()
          for kind, values in kinds.items()], '',
        f"普通问题误拦数（纯规则 / 理想语义 mock / 真实模型）：{summary['false_interruptions']['rule_only']} / {summary['false_interruptions']['rule_plus_ideal_semantics']} / {summary['false_interruptions']['rule_plus_real_model']}。仅统计无预期卡牌及无预期追问的题目因确认而暂停的次数。", '',
        f"语义跳过策略对比（旧→新）：真实模型请求 {old_requested}→{len(requested_results)} 次，漏报 FN {old_strategy_totals['fn']}→{summary['rule_plus_real_model']['fn']}。新策略只额外请求存在未解析强位置短语的句子。", '',
        f"真实语义请求 {summary['real_model_latency_ms']['request_count']} 次，规则精确跳过 {summary['real_model_latency_ms']['skipped_count']} 句；请求耗时 p50 **{summary['real_model_latency_ms']['p50']} ms**、p95 **{summary['real_model_latency_ms']['p95']} ms**、最大 **{summary['real_model_latency_ms']['max']} ms**；超时 {summary['real_model_latency_ms']['timeout_count']} 次，错误降级 {summary['real_model_latency_ms']['fallback_count']} 次。", '',
        f"提示词字符数 p50/max：{summary['request_shape']['prompt_chars_p50']}/{summary['request_shape']['prompt_chars_max']}；输出上限 {summary['request_shape']['max_output_tokens']} tokens。", '',
        '| 题号 | 标签 | TP | FP | FN | 追问正确/总数 | 识别耗时 ms | 降级 |', '|---|---|---:|---:|---:|---:|---:|---|',
    ]
    for item in real_results:
        metrics = item['metrics']
        state = (item.get('semantic_status', 'fallback') +
                 (':' + str(item.get('fallback_reason')) if item.get('fallback_reason') else
                  ':' + str(item.get('skip_reason')) if item.get('skip_reason') else ''))
        clarification = item['clarifications']
        markdown.append(f"| {item['id']} | {item['label']} | {metrics['tp']} | {metrics['fp']} | {metrics['fn']} | {clarification['correct']}/{clarification['total']} | {item['elapsed_ms']} | {state} |")
    markdown.extend(['', '本表评估卡名抽取与候选核验；不评估、也不代表待审裁定正确性。'])
    (REPORT_DIR / 'card-mention-evaluation.md').write_text('\n'.join(markdown) + '\n', encoding='utf-8')
    print(json.dumps({key: value for key, value in summary.items() if key != 'cases'}, ensure_ascii=False))


if __name__ == '__main__':
    asyncio.run(main())
