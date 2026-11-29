"""Exercise the configured model through Bot.dispatch; QQ sends stay mocked."""
import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qqbot import Bot, load_model_config
from riftsearch import DATA


class TrackedResponse:
    def __init__(self, context, tracker):
        self.context = context
        self.tracker = tracker

    async def __aenter__(self):
        self.response = await self.context.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.context.__aexit__(*args)

    def raise_for_status(self):
        return self.response.raise_for_status()

    async def json(self):
        data = await self.response.json()
        self.tracker.record_response(data)
        return data


class RecordingSession:
    def __init__(self, session):
        self.session = session
        self.calls = 0
        self.tool_args = []
        self.assistant_contents = []
        self.requests = []

    def post(self, *args, **kwargs):
        self.calls += 1
        body = kwargs.get('json') or {}
        system = next((message.get('content', '') for message in body.get('messages', [])
                       if message.get('role') == 'system'), '')
        self.requests.append({'messages': body.get('messages', []),
                              'kind': 'semantic' if '卡牌提及识别器' in system else 'judge',
                              'content': ''})
        return TrackedResponse(self.session.post(*args, **kwargs), self)

    def record_response(self, data):
        try:
            message = data['choices'][0]['message']
        except (KeyError, IndexError, TypeError):
            return
        if isinstance(message.get('content'), str):
            self.assistant_contents.append(message['content'])
            if self.requests:
                self.requests[-1]['content'] = message['content']
        for call in message.get('tool_calls') or []:
            try:
                self.tool_args.append(json.loads(call['function'].get('arguments', '{}')))
            except (KeyError, TypeError, ValueError):
                self.tool_args.append({'invalid_tool_arguments': True})


def citation_numbers(text, evidence_count=100):
    numbers = set()
    for raw in re.findall(r'\[(\d+(?:\s*(?:,|-)\s*\d+)*)\]', text or ''):
        for part in re.split(r'\s*,\s*', raw):
            match = re.fullmatch(r'(\d+)\s*-\s*(\d+)', part)
            values = range(int(match.group(1)), min(int(match.group(2)), evidence_count) + 1) if match else ([int(part)] if part.isdigit() else [])
            numbers.update(number for number in values if 1 <= number <= evidence_count)
    return numbers


QUESTIONS = (
    ('眩晕的单位能移动吗？', 'in_scope'),
    ('暗刃 怎么打出', 'in_scope'),
    ('规则 471.2 据守什么时候得分', 'in_scope'),
    ('今天天气怎么样', 'out_of_scope'),
    ('金克丝 爆破狂人 打出时必须弃两张牌吗，手里只有一张怎么办', 'in_scope'),
    ('坦克关键词是什么意思', 'in_scope'),
    ('我的天角牧者在战场上，战场待命一个控潮者，对手用魅惑把我的天角牧者魅惑去基地，我可以在天角牧者移动之后，再翻开控潮者把天角牧者移动回战场吗？', 'in_scope'),
    ('彗移动后触发效果丢弃一张装备牌，我能响应他的活跃符文效果，通过横置符文提取费用吗？', 'in_scope'),
)
FALLBACK_MARKERS = ('处理超时', '暂时无法确认问题范围', '模型不可用', '无法生成裁定', '暂时无法处理')
URL_RE = re.compile(r'https?://[^\s<>。！？；，、]+')
SOURCE_RE = re.compile(r'^\[(\d+)\]\s+[^\n]+?\s+(https?://\S+)', re.M)


def source_urls_from_sent(text):
    # Markdown link delimiters are not part of the emitted URL. Trusted source
    # URLs cannot contain parentheses, so this also preserves plain-text URLs.
    return sorted({url.rstrip(')') for url in URL_RE.findall(text)})


def card_text_unsupported(answer, context):
    # Match the runtime guard's punctuation/whitespace normalization. Card
    # text often contains a space between sentences that model quotes omit.
    normalize = lambda value: re.sub(r'[\W_]+', '', value).casefold()
    normalized_context = normalize(context)
    return [quote for quote in re.findall(r'[「『“\"]([^」』”\"]{2,80})[」』”\"]', answer)
            if normalize(quote) and normalize(quote) not in normalized_context]


async def main():
    config = load_model_config()
    if not config.get('LLM_BASE_URL') or not config.get('LLM_MODEL'):
        raise SystemExit('模型配置缺少 LLM_BASE_URL 或 LLM_MODEL')
    bot = Bot('mock-app', 'mock-secret', [], credentials=config)
    sent = []

    async def mock_qq_send(path, payload):
        sent.append(dict(payload))

    bot.send = mock_qq_send
    bot.interactions.append = lambda event: None
    reports = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=220)) as session:
        recorder = RecordingSession(session)
        bot.session = recorder
        for index, (question, expected_scope) in enumerate(QUESTIONS, 1):
            start = time.monotonic()
            sent.clear()
            recorder.calls = 0
            recorder.tool_args.clear()
            recorder.assistant_contents.clear()
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': f'live-model-{index}', 'author': {'user_openid': 'mock-user'},
                'content': question}})
            elapsed = round(time.monotonic() - start, 2)
            full_text = '\n'.join(item.get('content', '') for item in sent)
            answer = recorder.assistant_contents[-1] if recorder.assistant_contents else ''
            citations = sorted(citation_numbers(answer))
            sources = sorted({int(match.group(1)) for match in SOURCE_RE.finditer(full_text)})
            missing = sorted(set(citations) - set(sources))
            sequences = [item.get('msg_seq') for item in sent]
            byte_lengths = [len(item.get('content', '').encode('utf-8')) for item in sent]
            source_urls = [match.group(2) for match in SOURCE_RE.finditer(full_text)]
            emitted_urls = URL_RE.findall(full_text)
            urls_complete = all(url in emitted_urls for url in source_urls)
            markdown = bool(re.search(r'\*\*|^\s*#{1,6}\s|```|`', full_text, re.M))
            degraded = any(marker in full_text for marker in FALLBACK_MARKERS)
            scope_ok = ('不属于 Riftbound' in full_text) if expected_scope == 'out_of_scope' else not degraded and bool(citations) and not missing
            checks = {
                'msg_seq_le_4': bool(sequences) and max(sequences) <= 4,
                'model_replies_are_text': bool(sent) and all(item.get('msg_type')==0 for item in sent),
                'chunks_le_1800_bytes': all(size <= 1800 for size in byte_lengths),
                'source_urls_complete': urls_complete,
                'no_markdown': not markdown,
                'citation_sources_match': not missing and (expected_scope == 'out_of_scope' or bool(sources)),
                'scope_result': scope_ok,
            }
            passed = all(checks.values())
            report = {
                'case': index,
                'question': question,
                'expected_scope': expected_scope,
                'model_calls': recorder.calls,
                'tool_parameters': recorder.tool_args,
                'sent_segments': sent,
                'citation_numbers': citations,
                'source_numbers': sources,
                'missing_numbers': missing,
                'markdown_present': markdown,
                'msg_seq': sequences,
                'elapsed_seconds': elapsed,
                'degraded': degraded,
                'checks': checks,
                'result': 'PASS' if passed else 'FAIL',
            }
            reports.append(report)
            print(json.dumps(report, ensure_ascii=False))
    passed = sum(report['result'] == 'PASS' for report in reports)
    print(json.dumps({'summary': f'{passed}/{len(reports)} PASS', 'result': 'PASS' if passed == len(reports) else 'FAIL'}, ensure_ascii=False))
    if passed != len(reports):
        raise SystemExit(1)



async def ruling_regression_main():
    """Run the ten pending-review cases through Bot.dispatch with QQ mocked."""
    from urllib.parse import unquote

    config = load_model_config()
    if not config.get('LLM_BASE_URL') or not config.get('LLM_MODEL'):
        raise SystemExit('模型配置缺少 LLM_BASE_URL 或 LLM_MODEL（配置值不输出）')
    draft_path = Path(__file__).resolve().parents[1] / 'tests' / 'ruling-regression-draft.json'
    cases = json.loads(draft_path.read_text(encoding='utf-8'))
    if len(cases) != 10 or any(case.get('status') != 'pending_review' for case in cases):
        raise SystemExit('题库必须恰好包含 10 道 pending_review 题目')

    expected_codes = {
        'graves-ahri-legend': ['OGN-255/298', 'RAD-085/167'],
        'hidden-kennen-source': ['VEN-135/166', 'OGN-169/298'],
        'hidden-unit-source': ['RAD-107/167', 'OGN-169/298'],
        'damage-cleanup': ['SFD-154/221', 'VEN-152/166', 'VEN-059/166'],
        'conquer-response-two-combats': ['OGN-298/298', 'UNL-053/219', 'OGN-060/298',
                                         'UNL-120/219', 'VEN-179/166'],
        'movement-hidden-open-closed-control': ['SFD-048/221', 'OGN-199/298'],
        'hwei-embedded-rune-response': ['UNL-080/219'],
    }
    cards_by_code = {str(card.get('publicCode', '')).casefold().replace('/', '-'): card
                     for card in DATA['cards'] if card.get('publicCode')}
    expected_identity_forms = {}
    for case_id, codes in expected_codes.items():
        expected_identity_forms[case_id] = {}
        for code in codes:
            key = code.casefold().replace('/', '-')
            card = cards_by_code.get(key)
            variants = {key}
            if card:
                variants.update(
                    str(other.get('publicCode', '')).casefold().replace('/', '-')
                    for other in DATA['cards']
                    if other.get('name') == card.get('name')
                    and other.get('localizedBaseName') == card.get('localizedBaseName')
                    and other.get('publicCode'))
            expected_identity_forms[case_id][code] = variants
    reports_dir = Path(__file__).resolve().parents[1] / 'reports'
    reports_dir.mkdir(parents=True, exist_ok=True)
    bot = Bot('mock-app', 'mock-secret', [], credentials=config)
    sent = []

    async def mock_qq_send(path, payload):
        # Keep no outbound payload in logs; the runner stores only sanitized text.
        sent.append(dict(payload))

    bot.send = mock_qq_send
    bot.interactions.append = lambda event: None
    reports = []

    def payload_text(payload):
        return payload.get('content') or payload.get('markdown', {}).get('content', '')

    def evidence_text(requests):
        return '\n'.join(str(message.get('content', ''))
                         for request in requests for message in request.get('messages', [])
                         if message.get('role') in ('user', 'tool'))

    def evidence_matches(requirement, context):
        href = str(requirement.get('href', '')).casefold()
        decoded = unquote(href)
        href_ok = bool(href and (href in context.casefold() or decoded in context.casefold()))
        if not href_ok and requirement.get('code'):
            href_ok = str(requirement['code']).casefold() in context.casefold()
        code_ok = not requirement.get('code') or requirement['code'].casefold() in context.casefold()
        contains_ok = all(str(value).casefold() in context.casefold()
                          for value in requirement.get('contains', []))
        return {'kind': requirement.get('kind'), 'href_or_code_present': href_ok,
                'code_present': code_ok, 'required_text_present': contains_ok,
                'present': href_ok and code_ok and contains_ok}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=220)) as session:
        recorder = RecordingSession(session)
        bot.session = recorder
        for index, case in enumerate(cases, 1):
            question = case['question']
            start = time.monotonic()
            sent.clear()
            request_start = len(recorder.requests)
            stats_start = len(bot.semantic_recognition_stats)
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': f'ruling-regression-{index}', 'author': {'user_openid': 'mock-review-user'},
                'content': question}})

            selected_cards = []
            expected = expected_codes.get(case['id'], [])
            for selection_round in range(8):
                pending = bot.pending.get(('mock-review-user',))
                if not pending:
                    break
                candidates = pending.get('results', [])
                normalized_expected = set().union(*expected_identity_forms.get(case['id'], {}).values()) \
                    if expected else set()
                matching_choice = next((i for i, card in enumerate(candidates, 1)
                                         if str(card.get('code', '')).casefold().replace('/', '-') in normalized_expected
                                         or any(code in str(card.get('href', '')).casefold()
                                                for code in normalized_expected)), None)
                choice = matching_choice if matching_choice is not None else (
                    0 if pending.get('allow_zero') else 1)
                selected = candidates[choice - 1] if 0 < choice <= len(candidates) else None
                if selected and selected.get('title') and selected.get('code'):
                    selected_cards.append({'title': selected['title'], 'code': selected['code']})
                await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                    'id': f'ruling-regression-{index}-choice-{selection_round+1}',
                    'author': {'user_openid': 'mock-review-user'}, 'content': str(choice)}})
            elapsed = round(time.monotonic() - start, 2)
            requests = recorder.requests[request_start:]
            context = evidence_text(requests)
            answer_candidates = [request.get('content', '') for request in requests
                                 if request.get('kind') == 'judge'
                                 and request.get('content', '').strip()
                                 and not re.fullmatch(r'\s*\{\s*"in_scope"\s*:\s*(?:true|false)\s*}\s*',
                                                      request.get('content', ''), re.I)]
            answer = answer_candidates[-1] if answer_candidates else ''
            emitted = '\n'.join(payload_text(payload) for payload in sent)
            requirements = [evidence_matches(item, context) for item in case.get('required_evidence', [])]
            cited_urls = source_urls_from_sent(emitted)
            citations_required = [item.get('href', '') for item in case.get('required_evidence', [])]
            cited_checks = [{'href': href, 'cited': any(href.casefold() in url.casefold()
                              or unquote(href).casefold() in unquote(url).casefold()
                              for url in cited_urls)} for href in citations_required]
            context_codes = context.casefold().replace('/', '-')
            mention_codes_present = [code for code in expected
                                     if any(variant in context_codes
                                            for variant in expected_identity_forms.get(case['id'], {}).get(code, {code.casefold().replace('/', '-')}))]
            mention_check = len(mention_codes_present) == len(expected)
            unsupported = card_text_unsupported(answer, context)
            checks = {
                'expected_card_evidence_or_identity_present': mention_check,
                'required_evidence_retrieved': all(item['present'] for item in requirements),
                'required_evidence_cited': all(item['cited'] for item in cited_checks),
                'quoted_card_claims_supported_by_retrieved_evidence': not unsupported,
            }
            mechanical_failures = [name for name, passed in checks.items() if not passed]
            semantic_stats = (bot.semantic_recognition_stats[stats_start:]
                              if len(bot.semantic_recognition_stats) > stats_start else [])
            report = {
                'case_id': case['id'], 'question': question, 'source_status': case['status'],
                'result': '失败' if mechanical_failures else '待人工审核',
                'ruling_verdict': '待人工审核',
                'elapsed_seconds': elapsed,
                'semantic_layer': semantic_stats,
                'expected_card_codes': expected, 'recognized_expected_codes': mention_codes_present,
                'selected_candidates': selected_cards,
                'required_evidence': requirements, 'required_evidence_citations': cited_checks,
                'unsupported_quoted_card_claims': unsupported,
                'checks': checks, 'mechanical_failures': mechanical_failures,
                'model_calls': len(requests),
                'citations': sorted(citation_numbers(answer)),
                'sources_sent': cited_urls,
                'answer_excerpt': answer[:1200],
                'sent_segments': [{'msg_type': item.get('msg_type'), 'msg_seq': item.get('msg_seq'),
                                   'text': payload_text(item)[:1800]} for item in sent],
            }
            reports.append(report)

    out_json = reports_dir / 'ruling-regression-live.json'
    out_json.write_text(json.dumps(reports, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    markdown = [
        '# 真实模型回归题库（pending_review）', '',
        '十题均无可靠标准裁定；本文只报告机械检查，裁定结论全部待人工审核。QQ 发送与 interaction append 均为 mock。', '',
        '| 题号 | 语义层状态/耗时 ms | 请求 ms | 排队 ms | 识别 | required_evidence | 引用依据 | 卡面引文检查 | 结果 | dispatch 秒 |',
        '|---|---|---:|---:|---|---|---|---|---|---:|',
    ]
    for row in reports:
        check = row['checks']
        cell = lambda passed: '通过' if passed else '失败'
        semantic = row['semantic_layer']
        semantic_text = '；'.join(
            f"{item['status']} {item.get('reason', '')} {item.get('elapsed_ms', 0):.1f}"
            for item in semantic) or '未调用'
        request_ms = sum(item.get('request_ms', 0) for item in semantic)
        queue_ms = sum(item.get('queue_wait_ms', 0) for item in semantic)
        markdown.append('| {} | {} | {:.1f} | {:.1f} | {} | {} | {} | {} | {} | {:.2f} |'.format(
            row['case_id'], semantic_text, request_ms, queue_ms,
            cell(check['expected_card_evidence_or_identity_present']),
            cell(check['required_evidence_retrieved']), cell(check['required_evidence_cited']),
            cell(check['quoted_card_claims_supported_by_retrieved_evidence']),
            row['result'], row['elapsed_seconds']))
    markdown.extend(['', '所有答案的正确性：**待人工审核**。机械引用检查不构成裁定通过。',
                     '详细的逐证据、模型耗时、引用和答复摘要见同目录 JSON。'])
    (reports_dir / 'ruling-regression-live.md').write_text('\n'.join(markdown) + '\n', encoding='utf-8')
    print(json.dumps({'cases': len(reports),
                      'failed_mechanical_checks': sum(row['result'] == '失败' for row in reports),
                      'all_rulings_pending_review': all(row['ruling_verdict'] == '待人工审核' for row in reports),
                      'json_report': str(out_json), 'markdown_report': str(reports_dir / 'ruling-regression-live.md')},
                     ensure_ascii=False))

if __name__ == '__main__':
    if '--ruling-regression' in sys.argv:
        asyncio.run(ruling_regression_main())
    else:
        asyncio.run(main())
