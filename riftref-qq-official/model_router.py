"""Bounded per-message routing for the official bot's model chain."""
import asyncio
import json
import logging
import os
import time

import aiohttp

LOG = logging.getLogger(__name__)
EFFORTS = frozenset({'low', 'medium', 'high', 'xhigh', 'max'})
EFFORT_ORDER = ('low', 'medium', 'high', 'xhigh', 'max')
REASONING_STAGES = ('classify', 'semantic', 'reply')
MAX_FALLBACK_MODELS = 3
MIN_RETRY_REMAINING_SECONDS = 30
SINGLE_LAYER_RETRY_CATEGORIES = frozenset({'service', 'timeout', 'empty_reasoning'})
EMPTY_REASONING_KEYWORDS = (
    'spent on reasoning', 'empty reply', 'empty response',
)
EMPTY_REASONING_RETRY_MAX_TOKENS = 32768
EMPTY_REASONING_RETRY_MODES = frozenset({'low', 'tokens'})
DEFAULT_MODEL_EFFORTS = {
    'antigravity/gemini-3.8-flash': frozenset({'low', 'medium', 'high'}),
    'auto/gpt-6-luna': frozenset({'low', 'medium', 'high', 'xhigh'}),
    'group/bot': frozenset({'low', 'high', 'max'}),
    'group/deepseek-4.1-flash-auto': frozenset({'low', 'high', 'max'}),
    'deepseek/deepseek-flash': frozenset({'low', 'high', 'max'}),
    'opencode-go/deepseek-v4.1-flash': frozenset({'low', 'high', 'max'}),
}
MODEL_EFFORTS = dict(DEFAULT_MODEL_EFFORTS)
MODEL_UNAVAILABLE_CODES = frozenset({
    'model_not_found', 'model_not_supported', 'unsupported_model',
    'model_unavailable', 'unknown_model', 'invalid_model',
})
QUOTA_ERROR_KEYWORDS = (
    'individual quota reached', 'insufficient balance', 'insufficient_quota',
)
QUOTA_EXHAUSTED_MESSAGE = '大模型订阅额度已耗尽，请联系管理员。'
ERROR_BODY_SNIPPET_LIMIT = 4096
_fallback_limit_warning_emitted = False


FAILURE_LABELS = {
    'permission': '权限被拒绝', 'rate_limit': '请求被限流',
    'timeout': '响应超时', 'service': '服务故障',
    'connection': '连接失败', 'model_unavailable': '模型暂不可用',
    'invalid_output': '响应格式异常', 'request': '请求失败',
    'quota_exhausted': '额度耗尽', 'empty_reasoning': '服务故障',
}


class ModelFailure(Exception):
    def __init__(self, category, status=None, layers=None):
        self.category, self.status = category, status
        self.layers = tuple(layers or ())
        super().__init__(category)

    @property
    def user_message(self):
        reason = FAILURE_LABELS.get(self.category, '请求失败')
        return f'模型服务暂时不可用（{reason}），本次无法生成裁定。'


def normalize_reasoning_effort(value):
    if not isinstance(value, str):
        return None
    effort = value.strip().casefold()
    return effort if effort in EFFORTS else None


def configure_model_efforts(raw):
    """Merge optional per-model effort support from configuration.

    The built-in support table stays as the default; a deployment can extend or
    override it with a JSON object such as
    ``{"vendor/model": ["low", "high", "max"]}``.
    """
    global MODEL_EFFORTS
    if raw in (None, ''):
        MODEL_EFFORTS = dict(DEFAULT_MODEL_EFFORTS)
        return False
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            MODEL_EFFORTS = dict(DEFAULT_MODEL_EFFORTS)
            return True
    if not isinstance(raw, dict):
        MODEL_EFFORTS = dict(DEFAULT_MODEL_EFFORTS)
        return True
    configured = dict(DEFAULT_MODEL_EFFORTS)
    invalid = False
    for model, values in raw.items():
        if not isinstance(model, str) or not model.strip() or not isinstance(values, list):
            invalid = True
            continue
        efforts = {normalize_reasoning_effort(value) for value in values}
        if None in efforts or not efforts:
            invalid = True
            continue
        configured[model.strip()] = frozenset(efforts)
    MODEL_EFFORTS = configured
    return invalid


def supported_efforts(model):
    return MODEL_EFFORTS.get(model, EFFORTS)


def coerce_reasoning_effort(model, effort):
    """Return a legal effort for the model, mapping unsupported values nearby.

    ``medium`` must never reach a model that only accepts ``low/high/max``; it
    maps to the nearest supported level at or above it (``high`` for the two
    DeepSeek layers), or the highest supported level below it.
    """
    effort = normalize_reasoning_effort(effort)
    if effort is None:
        return None
    allowed = supported_efforts(model)
    if effort in allowed:
        return effort
    position = EFFORT_ORDER.index(effort)
    for candidate in EFFORT_ORDER[position + 1:]:
        if candidate in allowed:
            return candidate
    for candidate in reversed(EFFORT_ORDER[:position]):
        if candidate in allowed:
            return candidate
    return None


def reasoning_effort_supported(model, effort):
    return coerce_reasoning_effort(model, effort) is not None


def normalize_reasoning_policies(raw):
    """Return sanitized per-stage, per-model overrides and whether input was invalid."""
    if raw in (None, ''):
        return {}, False
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}, True
    if not isinstance(raw, dict):
        return {}, True
    result = {}
    invalid = False
    for stage, policy in raw.items():
        if stage not in REASONING_STAGES:
            invalid = True
            continue
        if isinstance(policy, str):
            effort = normalize_reasoning_effort(policy)
            if effort:
                result[stage] = effort
            else:
                invalid = True
            continue
        if not isinstance(policy, dict):
            invalid = True
            continue
        valid_models = {}
        for model, value in policy.items():
            if not isinstance(model, str) or not model.strip():
                invalid = True
                continue
            effort = coerce_reasoning_effort(model.strip(), value)
            if not effort:
                invalid = True
                continue
            valid_models[model.strip()] = effort
        if valid_models:
            result[stage] = valid_models
    return result, invalid


def normalize_fallback_models(model, fallback_models=None):
    """Parse an ordered comma-separated chain, keeping at most three distinct backups."""
    global _fallback_limit_warning_emitted
    if fallback_models is None:
        candidates = []
    elif isinstance(fallback_models, str):
        candidates = fallback_models.split(',')
    else:
        candidates = fallback_models
    result = []
    seen = {model.strip()} if isinstance(model, str) else {model}
    truncated = False
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        candidate = candidate.strip()
        if not candidate or candidate in seen:
            continue
        if len(result) >= MAX_FALLBACK_MODELS:
            truncated = True
            continue
        seen.add(candidate)
        result.append(candidate)
    if truncated and not _fallback_limit_warning_emitted:
        LOG.warning('model configuration ignored fallback models beyond limit %d',
                    MAX_FALLBACK_MODELS)
        _fallback_limit_warning_emitted = True
    return tuple(result)


def failure_kind(error):
    if isinstance(error, ModelFailure):
        return error.category, error.status, error.category in {
            'permission', 'rate_limit', 'service', 'connection', 'timeout',
            'model_unavailable', 'quota_exhausted', 'empty_reasoning'}
    if isinstance(error, (aiohttp.ContentTypeError, ValueError, KeyError, TypeError, IndexError)):
        return 'invalid_output', getattr(error, 'status', None), False
    if isinstance(error, aiohttp.ClientResponseError):
        status = error.status
        category = ('permission' if status in (401, 403) else
                    'rate_limit' if status == 429 else
                    'model_unavailable' if status in (400, 404, 422) else
                    'service' if 500 <= status <= 599 else 'request')
        return category, status, (status in (401, 403, 429, 400, 404, 422)
                                  or 500 <= status <= 599)
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return 'timeout', None, True
    if isinstance(error, aiohttp.ClientConnectionError):
        return 'connection', None, True
    return 'request', None, False


def _error_body_text(body):
    if body is None:
        return ''
    if isinstance(body, (dict, list)):
        try:
            text = json.dumps(body, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(body)
    else:
        text = str(body)
    return text[:ERROR_BODY_SNIPPET_LIMIT].casefold()


def has_quota_exhausted_body(body):
    text = _error_body_text(body)
    return any(keyword.casefold() in text for keyword in QUOTA_ERROR_KEYWORDS)


def has_empty_reasoning_body(body):
    """Return True when a 5xx body says the output budget was spent on reasoning."""
    text = _error_body_text(body)
    return any(keyword.casefold() in text for keyword in EMPTY_REASONING_KEYWORDS)


def empty_reasoning_retry_mode():
    """Return 'low' (default) or 'tokens' for the empty-reasoning retry."""
    value = os.environ.get('RIFTREF_EMPTY_REASONING_RETRY', '').strip().casefold()
    return value if value in EMPTY_REASONING_RETRY_MODES else 'low'


def _typed_model_unavailable(body):
    if not isinstance(body, dict):
        return False
    error = body.get('error')
    if not isinstance(error, dict):
        return False
    values = (error.get('type'), error.get('code'), error.get('kind'))
    normalized = {str(value).strip().casefold().replace('-', '_').replace(' ', '_')
                  for value in values if isinstance(value, str)}
    return bool(normalized & MODEL_UNAVAILABLE_CODES)


def response_failure(status, body=None):
    if status == 402 or has_quota_exhausted_body(body):
        return 'quota_exhausted', True
    if status in (401, 403):
        return 'permission', True
    if status == 429:
        return 'rate_limit', True
    if status in (400, 404, 422) or _typed_model_unavailable(body):
        return 'model_unavailable', True
    if isinstance(status, int) and 500 <= status <= 599:
        if has_empty_reasoning_body(body):
            return 'empty_reasoning', True
        return 'service', True
    return 'request', False


async def _read_error_body(response):
    """Read a bounded error body for classification only; never log it."""
    try:
        return await response.json(content_type=None)
    except Exception:
        pass
    try:
        text = await response.text()
    except Exception:
        return None
    return text[:ERROR_BODY_SNIPPET_LIMIT]


def assistant_message(message, source_model=None):
    """Keep portable tool fields; tag private reasoning so routing can scope it."""
    result = {'role': 'assistant', 'content': message.get('content')}
    calls = message.get('tool_calls')
    if calls:
        result['tool_calls'] = [
            {'id': call['id'], 'type': 'function',
             'function': {'name': call['function']['name'],
                          'arguments': call['function']['arguments']}}
            for call in calls]
    reasoning = message.get('reasoning_content')
    if isinstance(reasoning, str) and source_model:
        result['reasoning_content'] = reasoning
        result['_reasoning_model'] = source_model
    return result


def _messages_for_model(messages, target_model):
    portable = []
    for message in messages:
        if not isinstance(message, dict):
            portable.append(message)
            continue
        item = dict(message)
        reasoning_model = item.pop('_reasoning_model', None)
        if 'reasoning_content' in item and reasoning_model != target_model:
            item.pop('reasoning_content', None)
        portable.append(item)
    return portable


class ModelRouter:
    def __init__(self, model, fallback_model='', deadline=None, clock=time.monotonic,
                 *, fallback_models=None, reasoning_effort=None,
                 reasoning_effort_policies=None):
        self.model = model
        configured = fallback_model if fallback_models is None else fallback_models
        self.fallback_models = normalize_fallback_models(model, configured)
        self.fallback_model = self.fallback_models[0] if self.fallback_models else ''
        self.models = (model, *self.fallback_models)
        self.current_index = 0
        self.clock = clock
        self.deadline = deadline if deadline is not None else clock() + 240
        self.last_failure = None
        self.last_failures = []
        self.attempts = 0
        self.current_model = model
        self.reasoning_effort = normalize_reasoning_effort(reasoning_effort)
        self.reasoning_effort_policies, _ = normalize_reasoning_policies(reasoning_effort_policies)

    @property
    def use_fallback(self):
        return self.current_index > 0

    def reasoning_effort_for(self, model, stage='reply'):
        policy = self.reasoning_effort_policies.get(stage)
        if isinstance(policy, dict):
            effort = policy.get(model, policy.get('*', self.reasoning_effort))
        elif isinstance(policy, str):
            effort = policy
        else:
            effort = self.reasoning_effort
        return coerce_reasoning_effort(model, effort)

    def reasoning_enabled(self, stage):
        return any(self.reasoning_effort_for(model, stage) for model in self.models)

    def reasoning_summary(self):
        return '; '.join(
            stage + '=' + ','.join(
                model + ':' + (self.reasoning_effort_for(model, stage) or '未配置')
                for model in self.models)
            for stage in REASONING_STAGES)

    def _set_failure(self, layer, model, category, status=None):
        self.last_failures = [(layer, model, category, status)]
        self.last_failure = ModelFailure(
            category, status, layers=((layer, category, status),))
        return self.last_failure

    def _combined_failure(self):
        last = self.last_failures[-1]
        return ModelFailure(
            last[2], last[3],
            layers=tuple((layer, category, status)
                         for layer, _, category, status in self.last_failures))

    def _log_exhausted(self, stage):
        summary = 'model %s exhausted attempts=%d' % (stage, self.attempts)
        for layer, model, category, status in self.last_failures:
            role = 'primary' if layer == 1 else f'fallback{layer - 1}'
            detail = status if status is not None else 'none'
            summary += ' %s=%s %s model=%s' % (role, category, detail, model)
        LOG.warning(summary)

    def _raise_combined(self, stage):
        failure = self._combined_failure()
        self.last_failure = failure
        self._log_exhausted(stage)
        return failure

    def record_failure(self, category, status=None, layer=None, stage='reply'):
        layer = self.current_index + 1 if layer is None else layer
        self._set_failure(layer, self.current_model, category, status)
        LOG.warning('model_request category=%s status=%s model=%s layer=%s switched=False reasoning_effort=%s',
                    category, status, self.current_model, layer,
                    self.reasoning_effort_for(self.current_model, stage))
        return self.last_failure

    async def request(self, session, base_url, api_key, payload, timeout, *, stage='reply'):
        self.last_failures = []
        self.attempts = 0
        index = self.current_index
        retried = False
        retry_effort = None
        retry_max_tokens = None
        while index < len(self.models):
            model = self.models[index]
            self.current_index = index
            self.current_model = model
            remaining = self.deadline - self.clock()
            if remaining <= 0 or (index > 0 and remaining < 3):
                if self.last_failures:
                    self.last_failure = self._combined_failure()
                    self._log_exhausted(stage)
                    raise self.last_failure
                raise self.record_failure('timeout', layer=index + 1, stage=stage)
            effort = (retry_effort if retry_effort is not None
                      else self.reasoning_effort_for(model, stage))
            request_body = {**payload, 'model': model}
            request_body.pop('reasoning_effort', None)
            if effort:
                request_body['reasoning_effort'] = effort
            if retry_max_tokens is not None:
                request_body['max_tokens'] = retry_max_tokens
            if isinstance(request_body.get('messages'), list):
                request_body['messages'] = _messages_for_model(request_body['messages'], model)
            try:
                headers = {'Authorization': 'Bearer ' + api_key} if api_key else {}
                async with session.post(base_url.rstrip('/') + '/chat/completions',
                                        headers=headers, json=request_body,
                                        timeout=aiohttp.ClientTimeout(total=min(timeout, remaining))) as response:
                    status = getattr(response, 'status', None)
                    if isinstance(status, int) and status >= 400:
                        error_body = await _read_error_body(response)
                        category, switchable = response_failure(status, error_body)
                        raise ModelFailure(category, status)
                    response.raise_for_status()
                    data = await response.json()
            except Exception as error:
                self.attempts += 1
                if isinstance(error, ModelFailure):
                    category, status = error.category, error.status
                    switchable = failure_kind(error)[2]
                else:
                    category, status, switchable = failure_kind(error)
                retry_remaining = self.deadline - self.clock()
                retryable = (len(self.models) == 1
                             and not retried and switchable
                             and category in SINGLE_LAYER_RETRY_CATEGORIES
                             and (stage == 'reply' or category == 'empty_reasoning')
                             and retry_remaining >= MIN_RETRY_REMAINING_SECONDS)
                entry = (index + 1, model, category, status)
                if self.last_failures and self.last_failures[-1][0] == index + 1:
                    self.last_failures[-1] = entry
                else:
                    self.last_failures.append(entry)
                if retryable:
                    retried = True
                    if category == 'empty_reasoning':
                        if empty_reasoning_retry_mode() == 'low':
                            retry_effort = coerce_reasoning_effort(model, 'low')
                            if retry_effort not in ('low', 'high', 'max'):
                                retry_effort = coerce_reasoning_effort(model, 'high')
                            if retry_effort not in ('low', 'high', 'max'):
                                retry_effort = None
                        retry_max_tokens = max(
                            EMPTY_REASONING_RETRY_MAX_TOKENS,
                            int(payload.get('max_tokens') or 0))
                    LOG.warning('model_request category=%s status=%s model=%s layer=%s retry=1 remaining=%.1f reasoning_effort=%s',
                                category, status, model, index + 1,
                                retry_remaining, effort)
                    continue
                switching = bool(switchable and index + 1 < len(self.models))
                LOG.warning('model_request category=%s status=%s model=%s layer=%s switched=%s reasoning_effort=%s',
                            category, status, model, index + 1, switching, effort)
                if not switching:
                    if self.attempts > 1:
                        raise self._raise_combined(stage) from None
                    self.last_failure = ModelFailure(
                        category, status,
                        layers=((index + 1, category, status),))
                    raise self.last_failure from None
                index += 1
                self.current_index = index
                continue

            if (not isinstance(data, dict) or not isinstance(data.get('choices'), list)
                    or not data['choices'] or not isinstance(data['choices'][0], dict)
                    or not isinstance(data['choices'][0].get('message'), dict)):
                self.last_failure = self._set_failure(
                    index + 1, model, 'invalid_output')
                LOG.warning('model_request category=invalid_output status=None model=%s layer=%s switched=False reasoning_effort=%s',
                            model, index + 1, effort)
                raise self.last_failure
            self.last_failure = None
            self.last_failures = []
            self.current_model = model
            return data
        if self.last_failures:
            self.last_failure = self._combined_failure()
            self._log_exhausted(stage)
            raise self.last_failure
        raise ModelFailure('service')

    def failure_message(self):
        failure = self.last_failure or ModelFailure('service')
        layers = failure.layers
        if ((not layers and failure.category == 'quota_exhausted') or
                (layers and all(category == 'quota_exhausted'
                                for _, category, _ in layers))):
            return QUOTA_EXHAUSTED_MESSAGE
        if len(layers) < 2:
            return failure.user_message
        parts = []
        for position, (layer, category, _) in enumerate(layers):
            role = '主模型' if layer == 1 else f'备用模型{layer - 1}'
            parts.append(f'{role}：{FAILURE_LABELS.get(category, "请求失败")}')
        return ('模型服务暂时不可用（' + '；'.join(parts) +
                '），本次无法生成裁定。')

    def failure_fields(self):
        failure = self.last_failure
        if failure is None:
            return {}
        fields = {}
        for layer, category, status in failure.layers:
            role = 'primary' if layer == 1 else f'fallback{layer - 1}'
            fields[f'{role}_error'] = category
            if status is not None:
                fields[f'{role}_status'] = status
        return fields
