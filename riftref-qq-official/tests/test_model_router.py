import asyncio
import json
import logging
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

from model_router import (MAX_FALLBACK_MODELS, ModelFailure, ModelRouter,
                          assistant_message, coerce_reasoning_effort,
                          configure_model_efforts, normalize_fallback_models,
                          normalize_reasoning_effort, normalize_reasoning_policies,
                          response_failure, has_quota_exhausted_body,
                          has_empty_reasoning_body, ERROR_BODY_SNIPPET_LIMIT,
                          EMPTY_REASONING_RETRY_MAX_TOKENS,
                          QUOTA_EXHAUSTED_MESSAGE)
import model_router
from referee import (Judge, REPLY_REQUEST_TIMEOUT_SECONDS,
                     MULTI_LAYER_REPLY_TIMEOUT_SECONDS,
                     SINGLE_LAYER_REPLY_TIMEOUT_SECONDS,
                     DEFAULT_REPLY_MAX_TOKENS, reply_max_tokens)
import qqbot


class FakeResponse:
    def __init__(self, result=None, error=None, status=None):
        self.result, self.error, self.status = result, error, status

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *args):
        return None

    def raise_for_status(self):
        if self.status is not None and self.status >= 400:
            raise aiohttp.ClientResponseError(None, (), status=self.status, message='private body')

    async def json(self, content_type=None):
        return self.result


class FakeSession:
    def __init__(self, *steps):
        self.steps = list(steps)
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append({'url': args[0], **kwargs})
        step = self.steps.pop(0)
        if isinstance(step, tuple) and len(step) == 2 and isinstance(step[0], int):
            return FakeResponse(result=step[1], status=step[0])
        return FakeResponse(error=step) if isinstance(step, Exception) else FakeResponse(result=step)


def response(content='ok', **message_fields):
    message = {'content': content, **message_fields}
    return {'choices': [{'message': message}]}


def http_error(status, message='remote response secret'):
    return aiohttp.ClientResponseError(None, (), status=status, message=message)


class ModelRouterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        configure_model_efforts(None)
        model_router._fallback_limit_warning_emitted = False

    def tearDown(self):
        configure_model_efforts(None)
        model_router._fallback_limit_warning_emitted = False
    async def test_switchable_http_connection_failures_try_backup_once(self):
        failures = [http_error(code) for code in (400, 401, 403, 404, 422, 429, 500, 503)]
        failures += [aiohttp.ServerDisconnectedError('private disconnect')]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__, status=getattr(failure, 'status', None)):
                session = FakeSession(failure, response('backup answer'))
                router = ModelRouter('main', 'auto/gpt-6-luna')
                with self.assertLogs('model_router', level='WARNING') as captured:
                    result = await router.request(session, 'http://127.0.0.1:3425/v1', '',
                                                  {'messages': []}, 35)
                self.assertEqual(result['choices'][0]['message']['content'], 'backup answer')
                self.assertEqual([call['json']['model'] for call in session.calls],
                                 ['main', 'auto/gpt-6-luna'])
                self.assertTrue(router.use_fallback)
                joined = '\n'.join(captured.output)
                self.assertNotIn('remote response secret', joined)
                self.assertNotIn('private disconnect', joined)
                self.assertIn('switched=True', joined)

    async def test_request_timeout_switches_to_backup(self):
        session = FakeSession(asyncio.TimeoutError('private timeout'),
                              response('backup answer'))
        router = ModelRouter('main', fallback_models='luna,opencode-go/deepseek-v4.1-flash,deepseek')
        with self.assertLogs('model_router', level='WARNING') as captured:
            result = await router.request(session, 'http://localhost/v1', '', {}, 30)
        self.assertEqual(result['choices'][0]['message']['content'], 'backup answer')
        self.assertEqual([call['json']['model'] for call in session.calls], ['main', 'luna'])
        self.assertTrue(router.use_fallback)
        self.assertIn('switched=True', '\n'.join(captured.output))
        self.assertNotIn('private timeout', '\n'.join(captured.output))

    async def test_sticky_fallback_and_new_message_start_at_main(self):
        session = FakeSession(http_error(403), response('fallback one'),
                              response('fallback two'), response('new message'))
        first = ModelRouter('main', 'backup')
        await first.request(session, 'http://localhost/v1', '', {}, 30)
        await first.request(session, 'http://localhost/v1', '', {}, 30)
        second = ModelRouter('main', 'backup')
        await second.request(session, 'http://localhost/v1', '', {}, 30)
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'backup', 'backup', 'main'])

    async def test_no_fallback_or_same_model_has_one_attempt(self):
        for fallback in ('', 'main'):
            with self.subTest(fallback=fallback):
                session = FakeSession(http_error(403))
                router = ModelRouter('main', fallback)
                with self.assertRaises(ModelFailure):
                    await router.request(session, 'http://localhost/v1', '', {}, 30)
                self.assertEqual(len(session.calls), 1)
                self.assertFalse(router.use_fallback)

    async def test_single_layer_service_failure_retries_same_model_once(self):
        session = FakeSession((502, {'error': {'message': 'private upstream body'}}),
                              response('retried answer'))
        router = ModelRouter('group/bot', fallback_models='')
        with self.assertLogs('model_router', level='WARNING') as captured:
            result = await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(result['choices'][0]['message']['content'], 'retried answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['group/bot', 'group/bot'])
        self.assertEqual(len(session.calls), 2)
        logs = '\n'.join(captured.output)
        self.assertIn('retry=1', logs)
        self.assertNotIn('private upstream body', logs)

    async def test_single_layer_timeout_retries_same_model_once(self):
        session = FakeSession(asyncio.TimeoutError('private timeout'),
                              response('retried answer'))
        router = ModelRouter('group/bot', fallback_models='')
        with self.assertLogs('model_router', level='WARNING') as captured:
            result = await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(result['choices'][0]['message']['content'], 'retried answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['group/bot', 'group/bot'])
        self.assertEqual(len(session.calls), 2)
        self.assertNotIn('private timeout', '\n'.join(captured.output))

    async def test_single_layer_retry_is_limited_to_one_extra_attempt(self):
        session = FakeSession((502, {}), (502, {}), response('third answer'))
        router = ModelRouter('group/bot', fallback_models='')
        with self.assertLogs('model_router', level='WARNING'):
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(caught.exception.category, 'service')
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(router.attempts, 2)
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（服务故障），本次无法生成裁定。')
        self.assertEqual(router.failure_fields(),
                         {'primary_error': 'service', 'primary_status': 502})

    async def test_single_layer_retry_needs_thirty_seconds_remaining(self):
        now = [220.0]
        session = FakeSession((502, {}), response('not used'))
        router = ModelRouter('group/bot', fallback_models='',
                             deadline=240.0, clock=lambda: now[0])
        with self.assertRaises(ModelFailure):
            await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(len(session.calls), 1)

    async def test_single_layer_retry_timeout_is_truncated_by_deadline(self):
        now = [100.0]
        session = FakeSession((502, {}), response('retried answer'))
        router = ModelRouter('group/bot', fallback_models='',
                             deadline=240.0, clock=lambda: now[0])
        await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(session.calls[0]['timeout'].total, 140.0)
        self.assertEqual(session.calls[1]['timeout'].total, 140.0)

    async def test_single_layer_retry_total_time_stays_within_deadline(self):
        now = [0.0]
        class TimeoutSession:
            def __init__(self):
                self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                now[0] += kwargs['timeout'].total
                return FakeResponse(error=asyncio.TimeoutError('private timeout'))
        session = TimeoutSession()
        router = ModelRouter('group/bot', fallback_models='',
                             deadline=240.0, clock=lambda: now[0])
        with self.assertLogs('model_router', level='WARNING'):
            with self.assertRaises(ModelFailure):
                await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual([call['timeout'].total for call in session.calls],
                         [150.0, 90.0])
        self.assertEqual(now[0], 240.0)
        self.assertEqual(router.attempts, 2)
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（响应超时），本次无法生成裁定。')

    async def test_single_layer_quota_permission_and_model_errors_do_not_retry(self):
        for status in (402, 403, 404, 429):
            with self.subTest(status=status):
                session = FakeSession(http_error(status))
                router = ModelRouter('group/bot', fallback_models='')
                with self.assertRaises(ModelFailure):
                    await router.request(session, 'http://localhost/v1', '', {}, 150)
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(router.attempts, 1)

    async def test_single_layer_retry_only_applies_to_reply_stage(self):
        for stage in ('classify', 'semantic'):
            with self.subTest(stage=stage):
                session = FakeSession((502, {}))
                router = ModelRouter('group/bot', fallback_models='')
                with self.assertRaises(ModelFailure):
                    await router.request(session, 'http://localhost/v1', '', {},
                                         150, stage=stage)
                self.assertEqual(len(session.calls), 1)
                self.assertEqual(router.attempts, 1)

    async def test_empty_reasoning_502_retries_with_low_effort_and_larger_limit(self):
        session = FakeSession(
            (502, {'error': {'message': 'an empty reply, cut at its length, '
                                        'the whole output spent on reasoning'}}),
            response('retried answer'))
        router = ModelRouter('group/bot', fallback_models='', reasoning_effort='high')
        payload = {'max_tokens': 12000, 'messages': [{'role': 'user', 'content': 'q'}]}
        with patch.dict(os.environ, {'RIFTREF_EMPTY_REASONING_RETRY': ''}):
            with self.assertLogs('model_router', level='WARNING') as captured:
                result = await router.request(session, 'http://localhost/v1', '',
                                              payload, 150)
        self.assertEqual(result['choices'][0]['message']['content'], 'retried answer')
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[0]['json']['reasoning_effort'], 'high')
        self.assertEqual(session.calls[0]['json']['max_tokens'], 12000)
        self.assertEqual(session.calls[1]['json']['reasoning_effort'], 'low')
        self.assertEqual(session.calls[1]['json']['max_tokens'],
                         EMPTY_REASONING_RETRY_MAX_TOKENS)
        logs = '\n'.join(captured.output)
        self.assertIn('category=empty_reasoning', logs)
        self.assertIn('retry=1', logs)
        self.assertNotIn('spent on reasoning', logs)

    async def test_empty_reasoning_tokens_mode_keeps_high_effort(self):
        session = FakeSession(
            (502, 'an empty reply: the whole output spent on reasoning'),
            response('ok'))
        router = ModelRouter('group/bot', fallback_models='', reasoning_effort='high')
        with patch.dict(os.environ, {'RIFTREF_EMPTY_REASONING_RETRY': 'tokens'}):
            await router.request(session, 'http://localhost/v1', '',
                                 {'max_tokens': 12000}, 150)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[1]['json']['reasoning_effort'], 'high')
        self.assertEqual(session.calls[1]['json']['max_tokens'],
                         EMPTY_REASONING_RETRY_MAX_TOKENS)

    async def test_plain_502_retries_without_changing_effort_or_limit(self):
        session = FakeSession(
            (502, {'error': {'message': 'private upstream body'}}),
            response('ok'))
        router = ModelRouter('group/bot', fallback_models='', reasoning_effort='high')
        await router.request(session, 'http://localhost/v1', '',
                             {'max_tokens': 12000}, 150)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[1]['json']['reasoning_effort'], 'high')
        self.assertEqual(session.calls[1]['json']['max_tokens'], 12000)

    async def test_empty_reasoning_retry_applies_to_classify_and_semantic(self):
        for stage in ('classify', 'semantic'):
            with self.subTest(stage=stage):
                session = FakeSession(
                    (502, {'error': 'an empty reply, spent on reasoning'}),
                    response('{}'))
                router = ModelRouter('group/bot', fallback_models='',
                                     reasoning_effort='high')
                await router.request(session, 'http://localhost/v1', '',
                                     {'max_tokens': 4096}, 20, stage=stage)
                self.assertEqual(len(session.calls), 2)
                self.assertEqual(session.calls[1]['json']['reasoning_effort'], 'low')
                self.assertEqual(session.calls[1]['json']['max_tokens'],
                                 EMPTY_REASONING_RETRY_MAX_TOKENS)

    async def test_empty_reasoning_retry_needs_thirty_seconds_remaining(self):
        now = [220.0]
        session = FakeSession(
            (502, {'error': 'an empty reply, spent on reasoning'}),
            response('not used'))
        router = ModelRouter('group/bot', fallback_models='',
                             deadline=240.0, clock=lambda: now[0])
        with self.assertRaises(ModelFailure) as caught:
            await router.request(session, 'http://localhost/v1', '',
                                 {'max_tokens': 12000}, 150)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(caught.exception.category, 'empty_reasoning')

    async def test_empty_reasoning_retry_effort_is_low_high_or_max_only(self):
        for model in ('group/bot', 'group/deepseek-4.1-flash-auto',
                      'deepseek/deepseek-flash',
                      'opencode-go/deepseek-v4.1-flash'):
            with self.subTest(model=model):
                session = FakeSession(
                    (502, {'error': 'an empty reply, spent on reasoning'}),
                    response('ok'))
                router = ModelRouter(model, fallback_models='',
                                     reasoning_effort='high')
                await router.request(session, 'http://localhost/v1', '',
                                     {'max_tokens': 12000}, 150)
                for call in session.calls:
                    effort = call['json']['reasoning_effort']
                    self.assertIn(effort, {'low', 'high', 'max'})
                    self.assertNotIn(effort, {'none', 'medium'})

    async def test_empty_reasoning_body_is_not_logged_raised_or_sent(self):
        body = {'error': {'message': 'an empty reply, the whole output spent on reasoning'}}
        session = FakeSession((502, body), (502, body))
        router = ModelRouter('group/bot', fallback_models='', reasoning_effort='high')
        with self.assertLogs('model_router', level='WARNING') as captured:
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '',
                                     {'max_tokens': 12000}, 150)
        self.assertEqual(caught.exception.category, 'empty_reasoning')
        for text in (str(caught.exception), router.failure_message(),
                     json.dumps(router.failure_fields()),
                     '\n'.join(captured.output)):
            self.assertNotIn('spent on reasoning', text)
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（服务故障），本次无法生成裁定。')
        self.assertEqual(router.failure_fields(),
                         {'primary_error': 'empty_reasoning', 'primary_status': 502})

    async def test_quota_body_with_reasoning_words_still_does_not_retry(self):
        session = FakeSession(
            (402, {'error': {'message': 'insufficient_quota; spent on reasoning'}}))
        router = ModelRouter('group/bot', fallback_models='')
        with self.assertRaises(ModelFailure) as caught:
            await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(caught.exception.category, 'quota_exhausted')
        self.assertEqual(len(session.calls), 1)

    def test_empty_reasoning_response_classification_and_body_limit(self):
        for body in ({'error': {'message': 'an empty reply, spent on reasoning'}},
                     'empty response'):
            self.assertEqual(response_failure(502, body), ('empty_reasoning', True))
        self.assertEqual(response_failure(500, 'empty reply'),
                         ('empty_reasoning', True))
        self.assertEqual(response_failure(502, {'error': {'message': 'private body'}}),
                         ('service', True))
        self.assertTrue(has_empty_reasoning_body('spent on reasoning'))
        self.assertFalse(has_empty_reasoning_body(
            'x' * ERROR_BODY_SNIPPET_LIMIT + ' spent on reasoning'))

    async def test_stage_efforts_keep_reply_high_when_classify_and_semantic_are_low(self):
        policies = {'classify': 'low', 'semantic': 'low', 'reply': 'high'}

        classify_session = FakeSession(response('{"in_scope":true}'))
        classify_router = ModelRouter('group/bot', fallback_models='',
                                      reasoning_effort='high',
                                      reasoning_effort_policies=policies)
        classify_judge = Judge([], classify_session, 'http://localhost/v1', '',
                               'group/bot', router=classify_router)
        await classify_judge.classify_question('规则问题')
        self.assertEqual(classify_session.calls[0]['json']['reasoning_effort'], 'low')

        semantic_session = FakeSession(response(json.dumps(
            {'mentions': [], 'ordinary_spans': []})))
        semantic_router = ModelRouter('group/bot', fallback_models='',
                                      reasoning_effort='high',
                                      reasoning_effort_policies=policies)
        semantic_judge = Judge([], semantic_session, 'http://localhost/v1', '',
                               'group/bot', router=semantic_router)
        await semantic_judge.identify_card_mentions('card query')
        self.assertEqual(semantic_session.calls[0]['json']['reasoning_effort'], 'low')

        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        reply_session = FakeSession(response('答案 [1]。'))
        reply_router = ModelRouter('group/bot', fallback_models='',
                                   reasoning_effort='high',
                                   reasoning_effort_policies=policies)
        reply_judge = Judge([], reply_session, 'http://localhost/v1', '',
                            'group/bot', search_tool=lambda **kwargs: [],
                            router=reply_router)
        await reply_judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(reply_session.calls[0]['json']['reasoning_effort'], 'high')

    async def test_single_layer_reply_timeout_is_truncated_by_deadline(self):
        now = [200.0]
        session = FakeSession(response('ok'))
        router = ModelRouter('group/bot', fallback_models='',
                             deadline=240.0, clock=lambda: now[0])
        await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(session.calls[0]['timeout'].total, 40.0)

    async def test_multi_layer_service_failure_switches_without_same_model_retry(self):
        session = FakeSession((502, {}), response('backup answer'))
        router = ModelRouter('main', fallback_models='backup')
        result = await router.request(session, 'http://localhost/v1', '', {}, 150)
        self.assertEqual(result['choices'][0]['message']['content'], 'backup answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'backup'])
        self.assertTrue(router.use_fallback)

    async def test_other_4xx_and_invalid_response_do_not_switch(self):
        for failure in (http_error(418), {'error': 'invalid-schema'}):
            session = FakeSession(failure)
            router = ModelRouter('main', 'backup')
            with self.assertRaises(ModelFailure):
                await router.request(session, 'http://localhost/v1', '', {}, 30)
            self.assertEqual([call['json']['model'] for call in session.calls], ['main'])
            self.assertFalse(router.use_fallback)

    async def test_model_unavailable_status_and_typed_error_advance_to_next_layer(self):
        cases = [(400, {'error': {'type': 'invalid_request_error'}}),
                 (404, {'error': {'message': 'private missing'}}),
                 (422, {'error': {}}),
                 (418, {'error': {'code': 'model_not_found', 'message': 'private body'}})]
        for status, body in cases:
            with self.subTest(status=status):
                session = FakeSession((status, body), response('next model succeeded'))
                router = ModelRouter('main', fallback_models='luna,deepseek')
                with self.assertLogs('model_router', level='WARNING') as captured:
                    result = await router.request(session, 'http://localhost/v1', '', {}, 20)
                self.assertEqual(result['choices'][0]['message']['content'], 'next model succeeded')
                self.assertEqual([call['json']['model'] for call in session.calls], ['main', 'luna'])
                self.assertIn('category=model_unavailable', '\n'.join(captured.output))
                self.assertNotIn('private', '\n'.join(captured.output))

    async def test_reasoning_policy_is_applied_per_layer_for_classification(self):
        policies = {
            'classify': {'antigravity/gemini-3.8-flash': 'medium',
                         'auto/gpt-6-luna': 'medium', 'deepseek/deepseek-flash': 'high'},
            'semantic': {'antigravity/gemini-3.8-flash': 'medium',
                         'auto/gpt-6-luna': 'medium', 'deepseek/deepseek-flash': 'high'},
            'reply': {'antigravity/gemini-3.8-flash': 'high',
                      'auto/gpt-6-luna': 'high', 'deepseek/deepseek-flash': 'high'},
        }
        session = FakeSession(http_error(429), http_error(403), response('{"in_scope":true}'))
        router = ModelRouter('antigravity/gemini-3.8-flash',
                             fallback_models='auto/gpt-6-luna,deepseek/deepseek-flash',
                             reasoning_effort='high', reasoning_effort_policies=policies)
        judge = Judge([], session, 'http://localhost/v1', '', 'antigravity/gemini-3.8-flash',
                      router=router)
        self.assertTrue(await judge.classify_question('规则问题'))
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['antigravity/gemini-3.8-flash', 'auto/gpt-6-luna',
                          'deepseek/deepseek-flash'])
        self.assertEqual([call['json']['reasoning_effort'] for call in session.calls],
                         ['medium', 'medium', 'high'])
        self.assertTrue(all(call['json']['max_tokens'] >= 4096 for call in session.calls))

    async def test_reasoning_output_limits_and_effort_for_semantic_and_reply(self):
        policies = {
            'semantic': {'antigravity/gemini-3.8-flash': 'medium',
                         'auto/gpt-6-luna': 'medium', 'deepseek/deepseek-flash': 'high'},
            'reply': {'antigravity/gemini-3.8-flash': 'high',
                      'auto/gpt-6-luna': 'high', 'deepseek/deepseek-flash': 'high'},
        }
        semantic_result = response(json.dumps({'mentions': [], 'ordinary_spans': []}))
        semantic_session = FakeSession(semantic_result)
        semantic_router = ModelRouter('antigravity/gemini-3.8-flash',
                                      fallback_models='auto/gpt-6-luna,deepseek/deepseek-flash',
                                      reasoning_effort='high', reasoning_effort_policies=policies)
        semantic_judge = Judge([], semantic_session, 'http://localhost/v1', '',
                               'antigravity/gemini-3.8-flash', router=semantic_router)
        self.assertEqual(await semantic_judge.identify_card_mentions('card query'),
                         {'mentions': [], 'ordinary_spans': []})
        self.assertEqual(semantic_session.calls[0]['json']['reasoning_effort'], 'medium')
        self.assertGreaterEqual(semantic_session.calls[0]['json']['max_tokens'], 4096)

        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        reply_session = FakeSession(response('答案 [1]。'))
        reply_router = ModelRouter('antigravity/gemini-3.8-flash',
                                   fallback_models='auto/gpt-6-luna,deepseek/deepseek-flash',
                                   reasoning_effort='high', reasoning_effort_policies=policies)
        reply_judge = Judge([], reply_session, 'http://localhost/v1', '',
                            'antigravity/gemini-3.8-flash',
                            search_tool=lambda **kwargs: [], router=reply_router)
        self.assertEqual((await reply_judge.reply('规则问题', initial_evidence=[evidence])).body,
                         '答案 [1]。')
        self.assertEqual(reply_session.calls[0]['json']['reasoning_effort'], 'high')
        self.assertGreaterEqual(reply_session.calls[0]['json']['max_tokens'],
                                DEFAULT_REPLY_MAX_TOKENS)

    async def test_reply_and_correction_use_twelve_thousand_output_limit(self):
        self.assertEqual(DEFAULT_REPLY_MAX_TOKENS, 12000)
        with patch.dict(os.environ, {'LLM_REPLY_MAX_TOKENS': ''}):
            self.assertEqual(reply_max_tokens(), 12000)
        with patch.dict(os.environ, {'LLM_REPLY_MAX_TOKENS': '16000'}):
            self.assertEqual(reply_max_tokens(), 16000)
        with patch.dict(os.environ, {'LLM_REPLY_MAX_TOKENS': '8000'}):
            self.assertEqual(reply_max_tokens(), 12000)
        with patch.dict(os.environ, {'LLM_REPLY_MAX_TOKENS': 'not-a-number'}):
            self.assertEqual(reply_max_tokens(), 12000)

        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(response('答案 [1]。'))
        router = ModelRouter('group/bot', fallback_models='',
                             reasoning_effort='high')
        judge = Judge([], session, 'http://localhost/v1', '', 'group/bot',
                      search_tool=lambda **kwargs: [], router=router)
        await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(session.calls[0]['json']['max_tokens'], 12000)

        correction_session = FakeSession(response('规则 811.1.d.3.a 不适用：来源仍在场。[2]'))
        correction_router = ModelRouter('group/bot', fallback_models='',
                                        reasoning_effort='high')
        correction_judge = Judge([], correction_session, 'http://localhost/v1', '',
                                 'group/bot', search_tool=lambda **kwargs: [],
                                 router=correction_router)
        rule = {'kind': 'Rule', 'code': '811.1.d.3.a', 'text': '目标指定失效。',
                'source_url': 'https://example.test/rule'}
        await correction_judge._request_mechanism_correction(
            [{'role': 'user', 'content': '问题'}], [(2, rule)])
        self.assertEqual(correction_session.calls[0]['json']['max_tokens'], 12000)

        override_session = FakeSession(response('答案 [1]。'))
        override_router = ModelRouter('group/bot', fallback_models='',
                                      reasoning_effort='high')
        override_judge = Judge([], override_session, 'http://localhost/v1', '',
                               'group/bot', search_tool=lambda **kwargs: [],
                               router=override_router)
        with patch.dict(os.environ, {'LLM_REPLY_MAX_TOKENS': '16000'}):
            await override_judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(override_session.calls[0]['json']['max_tokens'], 16000)

    def test_invalid_effort_never_serializes_none_and_model_support_is_checked(self):
        self.assertIsNone(normalize_reasoning_effort('none'))
        self.assertIsNone(normalize_reasoning_effort('off'))
        self.assertIsNone(normalize_reasoning_effort(''))
        policies, invalid = normalize_reasoning_policies({
            'classify': {'deepseek/deepseek-flash': 'medium',
                         'antigravity/gemini-3.8-flash': 'medium'},
            'reply': {'*': 'none'},
        })
        self.assertTrue(invalid)
        self.assertEqual(policies, {
            'classify': {'antigravity/gemini-3.8-flash': 'medium',
                         'deepseek/deepseek-flash': 'high'}})
        session = FakeSession(response('ok'))
        router = ModelRouter('main', reasoning_effort='none')
        awaitable = router.request(session, 'http://localhost/v1', '', {}, 10)
        asyncio.run(awaitable)
        self.assertNotIn('reasoning_effort', session.calls[0]['json'])

    def test_invalid_reasoning_config_warns_and_is_ignored(self):
        with self.assertLogs('riftref', level='WARNING') as captured:
            effort, policies = qqbot.normalize_reasoning_config({
                'LLM_REASONING_EFFORT': 'none',
                'LLM_REASONING_EFFORT_POLICIES': '{bad json'})
        self.assertIsNone(effort)
        self.assertEqual(policies, {})
        self.assertEqual(len(captured.output), 2)
        self.assertNotIn('none', '\n'.join(captured.output))

    def test_fallback_and_effort_configuration_helpers(self):
        self.assertEqual(normalize_fallback_models(
            'main', ' luna, deepseek, opencode, main, luna, third, fourth'),
            ('luna', 'deepseek', 'opencode'))
        self.assertEqual(response_failure(409, {'error': {'type': 'model_not_supported'}}),
                         ('model_unavailable', True))
        self.assertEqual(response_failure(418, {'error': {'message': 'model not found'}}),
                         ('request', False))

    async def test_three_tier_sticky_success_resets_for_new_message(self):
        session = FakeSession(http_error(403), http_error(429), response('DeepSeek first'),
                              response('DeepSeek second'), response('new main'))
        first = ModelRouter('main', fallback_models='luna,deepseek')
        await first.request(session, 'http://localhost/v1', '', {}, 20)
        await first.request(session, 'http://localhost/v1', '', {}, 20)
        second = ModelRouter('main', fallback_models='luna,deepseek')
        await second.request(session, 'http://localhost/v1', '', {}, 20)
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'luna', 'deepseek', 'deepseek', 'main'])
        self.assertEqual(first.current_index, 2)

    async def test_three_tier_failure_uses_last_category_and_caps_attempts(self):
        session = FakeSession(http_error(403, 'secret body'), http_error(429, 'secret body'),
                              http_error(503, 'secret body'))
        router = ModelRouter('main', fallback_models='luna,deepseek')
        with self.assertLogs('model_router', level='WARNING') as captured:
            with self.assertRaises(ModelFailure) as failure:
                await router.request(session, 'http://localhost/v1', '', {}, 20)
        self.assertEqual(failure.exception.category, 'service')
        self.assertEqual(failure.exception.status, 503)
        self.assertIn('服务故障', failure.exception.user_message)
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'luna', 'deepseek'])
        logs = '\n'.join(captured.output)
        self.assertIn('layer=1', logs)
        self.assertIn('layer=2', logs)
        self.assertIn('layer=3', logs)
        self.assertNotIn('secret body', logs)

    async def test_total_deadline_truncates_request_timeout(self):
        now = [10.0]
        session = FakeSession(response('ok'))
        router = ModelRouter('main', 'backup', deadline=15.0, clock=lambda: now[0])
        await router.request(session, 'http://localhost/v1', '', {}, 35)
        self.assertEqual(session.calls[0]['timeout'].total, 5.0)

    async def test_single_layer_reply_uses_relaxed_timeout(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(response('规则 424.1 适用。[1]'))
        router = ModelRouter('primary', fallback_models='',
                             reasoning_effort='high')
        judge = Judge([], session, 'http://localhost/v1', '', 'primary',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertIn('规则 424.1', result.body)
        self.assertEqual(REPLY_REQUEST_TIMEOUT_SECONDS, 150)
        self.assertEqual(SINGLE_LAYER_REPLY_TIMEOUT_SECONDS, 150)
        self.assertEqual(session.calls[0]['timeout'].total, 150)

    async def test_mechanism_correction_uses_single_layer_relaxed_timeout(self):
        session = FakeSession(response('规则 811.1.d.3.a 不适用：来源仍在场。[2]'))
        router = ModelRouter('primary', fallback_models='',
                             reasoning_effort='high')
        judge = Judge([], session, 'http://localhost/v1', '', 'primary',
                      search_tool=lambda **kwargs: [], router=router)
        rule = {'kind': 'Rule', 'code': '811.1.d.3.a',
                'text': '目标指定失效。', 'source_url': 'https://example.test/rule'}
        await judge._request_mechanism_correction(
            [{'role': 'user', 'content': '问题'}], [(2, rule)])
        self.assertEqual(session.calls[0]['timeout'].total, 150)

    async def test_two_layer_reply_timeouts_stay_within_180_seconds(self):
        now = [0.0]
        class TimeoutSession:
            def __init__(self):
                self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                now[0] += kwargs['timeout'].total
                return FakeResponse(error=asyncio.TimeoutError('private timeout'))
        session = TimeoutSession()
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna',
                             deadline=240.0, clock=lambda: now[0])
        with self.assertLogs('model_router', level='WARNING'):
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {},
                                     MULTI_LAYER_REPLY_TIMEOUT_SECONDS)
        self.assertEqual([call['timeout'].total for call in session.calls],
                         [90.0, 90.0])
        self.assertEqual(now[0], 180.0)
        self.assertEqual(caught.exception.layers,
                         ((1, 'timeout', None), (2, 'timeout', None)))

    async def test_three_layer_reply_timeouts_are_truncated_to_240(self):
        now = [0.0]
        class TimeoutSession:
            def __init__(self):
                self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                now[0] += kwargs['timeout'].total
                return FakeResponse(error=asyncio.TimeoutError('private timeout'))
        session = TimeoutSession()
        router = ModelRouter('primary', fallback_models='luna,opencode',
                             deadline=240.0, clock=lambda: now[0])
        with self.assertLogs('model_router', level='WARNING'):
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {},
                                     MULTI_LAYER_REPLY_TIMEOUT_SECONDS)
        self.assertEqual([call['timeout'].total for call in session.calls],
                         [90.0, 90.0, 60.0])
        self.assertEqual(now[0], 240.0)
        self.assertEqual(caught.exception.layers,
                         ((1, 'timeout', None), (2, 'timeout', None),
                          (3, 'timeout', None)))
        self.assertEqual(router.failure_fields(), {
            'primary_error': 'timeout', 'fallback1_error': 'timeout',
            'fallback2_error': 'timeout'})

    async def test_three_layer_all_failed_reply_hides_evidence_text(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密不得出现', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(http_error(403), http_error(429), http_error(503))
        router = ModelRouter('primary', fallback_models='luna,opencode')
        judge = Judge([], session, 'http://localhost/v1', '', 'primary',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertIn('主模型：权限被拒绝', result.body)
        self.assertIn('备用模型1：请求被限流', result.body)
        self.assertIn('备用模型2：服务故障', result.body)
        self.assertNotIn('备用模型3', result.body)
        self.assertNotIn('卡面原文秘密', result.body)
        self.assertIn('参考资料：[1]', result.body)
        self.assertEqual(result.references[0]['url'], 'https://riftref.org/zh/424.1')

    async def test_quota_exhausted_bodies_and_statuses_are_classified(self):
        bodies = (
            {'error': {'message': 'Individual quota reached'}},
            {'error': {'message': 'DeepSeek: Insufficient Balance'}},
            {'error': {'code': 'insufficient_quota'}},
            'Individual quota reached',
            'Insufficient Balance',
            'insufficient_quota',
        )
        for body in bodies:
            with self.subTest(body=body):
                self.assertTrue(has_quota_exhausted_body(body))
                self.assertEqual(response_failure(429, body),
                                 ('quota_exhausted', True))
                self.assertEqual(response_failure(402, body),
                                 ('quota_exhausted', True))
        self.assertEqual(response_failure(402, None), ('quota_exhausted', True))
        self.assertEqual(response_failure(429, {'error': {'message': 'slow down'}}),
                         ('rate_limit', True))

    async def test_quota_keyword_is_ignored_beyond_body_limit(self):
        body = 'x' * 4097 + 'Insufficient Balance'
        self.assertFalse(has_quota_exhausted_body(body))

    async def test_error_body_read_failure_keeps_status_classification(self):
        class BrokenBodyResponse(FakeResponse):
            async def json(self, content_type=None):
                raise ValueError('not json')

            async def text(self):
                raise RuntimeError('body read failed')

        class BrokenSession:
            def __init__(self, status):
                self.status = status

            def post(self, *args, **kwargs):
                return BrokenBodyResponse(status=self.status)

        for status, expected in ((429, 'rate_limit'), (402, 'quota_exhausted')):
            with self.subTest(status=status):
                router = ModelRouter('group/deepseek-4.1-flash-auto')
                with self.assertRaises(ModelFailure) as caught:
                    await router.request(BrokenSession(status),
                                         'http://127.0.0.1:3425/v1', '', {}, 90)
                self.assertEqual(caught.exception.category, expected)

    async def test_quota_failure_switches_and_successful_luna_answers(self):
        body = {'error': {'message': 'Individual quota reached'}}
        session = FakeSession((402, body), response('luna answer'))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna')
        result = await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(result['choices'][0]['message']['content'], 'luna answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['group/deepseek-4.1-flash-auto', 'auto/gpt-6-luna'])
        self.assertTrue(router.use_fallback)

    async def test_all_quota_failures_use_fixed_message_without_body_leak(self):
        body = {'error': {'message': 'Insufficient Balance secret-account-42'}}
        session = FakeSession((402, body), (402, body))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna')
        with self.assertLogs('model_router', level='WARNING') as captured:
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(caught.exception.category, 'quota_exhausted')
        self.assertEqual(router.failure_message(), QUOTA_EXHAUSTED_MESSAGE)
        self.assertEqual(router.failure_fields(), {
            'primary_error': 'quota_exhausted', 'primary_status': 402,
            'fallback1_error': 'quota_exhausted', 'fallback1_status': 402})
        self.assertNotIn('secret-account-42', router.failure_message())
        self.assertNotIn('secret-account-42', '\n'.join(captured.output))

    async def test_single_quota_failure_uses_fixed_message(self):
        session = FakeSession((402, None))
        router = ModelRouter('group/deepseek-4.1-flash-auto')
        with self.assertRaises(ModelFailure):
            await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(router.failure_message(), QUOTA_EXHAUSTED_MESSAGE)

    async def test_429_quota_body_switches_to_luna(self):
        body = {'error': {'message': 'individual quota reached'}}
        session = FakeSession((429, body), response('luna answer'))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna')
        result = await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(result['choices'][0]['message']['content'], 'luna answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['group/deepseek-4.1-flash-auto', 'auto/gpt-6-luna'])

    async def test_quota_and_mixed_failures_keep_layered_message(self):
        body = {'error': {'message': 'individual quota reached'}}
        session = FakeSession((402, body), asyncio.TimeoutError('private timeout'))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna')
        with self.assertRaises(ModelFailure) as caught:
            await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(caught.exception.category, 'timeout')
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（主模型：额度耗尽；'
                         '备用模型1：响应超时），本次无法生成裁定。')

    async def test_timeout_then_quota_keeps_layered_message(self):
        body = {'error': {'message': 'individual quota reached'}}
        session = FakeSession(asyncio.TimeoutError('private timeout'), (402, body))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna')
        with self.assertRaises(ModelFailure) as caught:
            await router.request(session, 'http://localhost/v1', '', {}, 90)
        self.assertEqual(caught.exception.category, 'quota_exhausted')
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（主模型：响应超时；'
                         '备用模型1：额度耗尽），本次无法生成裁定。')

    def test_group_model_accepts_high_effort(self):
        configure_model_efforts(None)
        for model in ('group/bot', 'group/deepseek-4.1-flash-auto'):
            with self.subTest(model=model):
                self.assertEqual(coerce_reasoning_effort(model, 'high'), 'high')
                self.assertEqual(coerce_reasoning_effort(model, 'medium'), 'high')

    def test_empty_fallback_keeps_group_bot_as_a_single_layer(self):
        router = ModelRouter('group/bot', fallback_models='',
                             reasoning_effort='high')
        self.assertEqual(router.models, ('group/bot',))
        self.assertEqual(router.fallback_models, ())
        self.assertEqual(router.reasoning_effort_for('group/bot'), 'high')

    async def test_single_layer_failures_use_generic_message(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密', 'source_url': 'https://rifref.test/424.1'}
        cases = (
            ('service', (http_error(503), http_error(503)), '服务故障', 2),
            ('timeout', (asyncio.TimeoutError('private timeout'),
                         asyncio.TimeoutError('private timeout')), '响应超时', 2),
            ('rate', (http_error(429),), '请求被限流', 1),
            ('connection', (aiohttp.ClientConnectionError('private connection'),),
             '连接失败', 1),
        )
        for name, failures, label, calls in cases:
            with self.subTest(case=name):
                session = FakeSession(*failures)
                router = ModelRouter('group/bot', fallback_models='',
                                     reasoning_effort='high')
                judge = Judge([], session, 'http://127.0.0.1:3425/v1', '',
                              'group/bot', search_tool=lambda **kwargs: [],
                              router=router)
                result = await judge.reply('规则问题', initial_evidence=[evidence])
                self.assertEqual(len(session.calls), calls)
                self.assertIn(label, result.body)
                self.assertNotIn('备用', result.body)
                self.assertNotIn('第 1 层', result.body)
                self.assertNotIn('卡面原文秘密', result.body)
                self.assertNotIn('private', result.body)
                self.assertNotIn('remote response secret', result.body)

    async def test_single_layer_quota_uses_fixed_message_once(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密', 'source_url': 'https://rifref.test/424.1'}
        body = {'error': {'message': 'Insufficient Balance private-account'}}
        session = FakeSession((402, body))
        router = ModelRouter('group/bot', fallback_models='',
                             reasoning_effort='high')
        judge = Judge([], session, 'http://127.0.0.1:3425/v1', '',
                      'group/bot', search_tool=lambda **kwargs: [],
                      router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(len(session.calls), 1)
        self.assertIn(QUOTA_EXHAUSTED_MESSAGE, result.body)
        self.assertNotIn('备用', result.body)
        self.assertNotIn('private-account', result.body)
        self.assertNotIn('卡面原文秘密', result.body)

    async def test_single_layer_error_body_is_not_sent_or_logged(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密', 'source_url': 'https://rifref.test/424.1'}
        body = {'error': {'message': 'private-upstream-body'}}
        session = FakeSession((503, body), (503, body))
        router = ModelRouter('group/bot', fallback_models='',
                             reasoning_effort='high')
        judge = Judge([], session, 'http://127.0.0.1:3425/v1', '',
                      'group/bot', search_tool=lambda **kwargs: [],
                      router=router)
        with self.assertLogs('model_router', level='WARNING') as captured:
            result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(len(session.calls), 2)
        joined = result.body + '\n' + '\n'.join(captured.output)
        self.assertNotIn('private-upstream-body', joined)
        self.assertNotIn('卡面原文秘密', joined)
        self.assertNotIn('备用', result.body)

    async def test_group_failure_switches_to_luna_with_high_effort_on_both(self):
        session = FakeSession(http_error(503), response('luna answer'))
        router = ModelRouter('group/deepseek-4.1-flash-auto',
                             fallback_models='auto/gpt-6-luna',
                             reasoning_effort='high')
        result = await router.request(session, 'http://127.0.0.1:3425/v1', '',
                                      {'messages': []}, 90)
        self.assertEqual(result['choices'][0]['message']['content'], 'luna answer')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['group/deepseek-4.1-flash-auto', 'auto/gpt-6-luna'])
        self.assertEqual([call['json']['reasoning_effort']
                          for call in session.calls], ['high', 'high'])

    async def test_no_backup_attempt_when_less_than_three_seconds_remain(self):
        now = [0.0]
        class AdvancingSession:
            def __init__(self): self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                class TimeoutResponse(FakeResponse):
                    async def __aenter__(inner):
                        now[0] = 3.0
                        raise asyncio.TimeoutError()
                return TimeoutResponse()
        session = AdvancingSession()
        router = ModelRouter('main', 'backup', deadline=5.0, clock=lambda: now[0])
        with self.assertRaises(ModelFailure) as caught:
            await router.request(session, 'http://localhost/v1', '', {}, 35)
        self.assertEqual(caught.exception.category, 'timeout')
        self.assertEqual(len(session.calls), 1)

    async def test_classifier_falls_back_and_invalid_content_does_not(self):
        valid = response('{"in_scope":true}')
        session = FakeSession(http_error(403), valid)
        router = ModelRouter('main', 'backup')
        judge = Judge([], session, 'http://localhost/v1', '', 'main', router=router)
        self.assertTrue(await judge.classify_question('rules'))
        self.assertTrue(router.use_fallback)
        self.assertEqual([call['json']['model'] for call in session.calls], ['main', 'backup'])

        primary_session = FakeSession(valid)
        primary_router = ModelRouter('main', 'backup')
        primary_judge = Judge([], primary_session, 'http://localhost/v1', '', 'main',
                              router=primary_router)
        self.assertTrue(await primary_judge.classify_question('rules'))
        self.assertEqual([call['json']['model'] for call in primary_session.calls], ['main'])
        self.assertFalse(primary_router.use_fallback)

        invalid_session = FakeSession(response('not json'))
        invalid_router = ModelRouter('main', 'backup')
        invalid_judge = Judge([], invalid_session, 'http://localhost/v1', '', 'main',
                              router=invalid_router)
        self.assertIsNone(await invalid_judge.classify_question('rules'))
        self.assertEqual(len(invalid_session.calls), 1)
        self.assertEqual(invalid_router.last_failure.category, 'invalid_output')

    async def test_semantic_valid_json_falls_back_but_invalid_schema_does_not(self):
        valid = response(json.dumps({'mentions': [], 'ordinary_spans': []}))
        session = FakeSession(http_error(429), valid)
        router = ModelRouter('main', 'backup')
        judge = Judge([], session, 'http://localhost/v1', '', 'main', router=router)
        self.assertEqual(await judge.identify_card_mentions('query'),
                         {'mentions': [], 'ordinary_spans': []})
        self.assertEqual([call['json']['model'] for call in session.calls], ['main', 'backup'])

        primary_session = FakeSession(valid)
        primary_router = ModelRouter('main', 'backup')
        primary_judge = Judge([], primary_session, 'http://localhost/v1', '', 'main',
                              router=primary_router)
        self.assertEqual(await primary_judge.identify_card_mentions('query'),
                         {'mentions': [], 'ordinary_spans': []})
        self.assertEqual([call['json']['model'] for call in primary_session.calls], ['main'])
        self.assertFalse(primary_router.use_fallback)

        invalid = FakeSession(response('{"mentions":[]}'))
        invalid_router = ModelRouter('main', 'backup')
        invalid_judge = Judge([], invalid, 'http://localhost/v1', '', 'main', router=invalid_router)
        with self.assertRaisesRegex(ValueError, 'semantic_invalid_output'):
            await invalid_judge.identify_card_mentions('query')
        self.assertEqual(len(invalid.calls), 1)
        self.assertEqual(invalid_router.last_failure.category, 'invalid_output')

    async def test_reply_main_success_never_calls_backup(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(response('主模型答案 [1]。'))
        router = ModelRouter('main', 'backup')
        judge = Judge([], session, 'http://localhost/v1', '', 'main',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(result.body, '主模型答案 [1]。')
        self.assertEqual([call['json']['model'] for call in session.calls], ['main'])
        self.assertFalse(router.use_fallback)

    async def test_tool_round_failover_keeps_normalized_assistant_and_tool_context(self):
        call = {'id': 'tool-1', 'type': 'function',
                'function': {'name': 'search_riftref', 'arguments': '{"kind":"rule","query":"more"}'}}
        session = FakeSession(response(None, tool_calls=[call], vendor_field='discard',
                                        reasoning_content='primary private reasoning'),
                              http_error(503), http_error(403), response('依据 [1]。'))
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        judge = Judge([], session, 'http://localhost/v1', '', 'main',
                      search_tool=lambda **kwargs: [],
                      router=ModelRouter('main', fallback_models='luna,deepseek'))
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(result.body, '依据 [1]。')
        self.assertEqual(result.references[0]['url'], evidence['source_url'])
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'main', 'luna', 'deepseek'])
        messages = session.calls[3]['json']['messages']
        assistant = next(message for message in messages if message.get('role') == 'assistant')
        tool = next(message for message in messages if message.get('role') == 'tool')
        self.assertEqual(set(assistant), {'role', 'content', 'tool_calls'})
        self.assertEqual(set(assistant['tool_calls'][0]), {'id', 'type', 'function'})
        self.assertEqual(set(assistant['tool_calls'][0]['function']), {'name', 'arguments'})
        self.assertNotIn('reasoning_content', assistant)
        self.assertNotIn('_reasoning_model', assistant)
        self.assertEqual(tool['tool_call_id'], 'tool-1')
        self.assertTrue(tool['content'])
        self.assertEqual(assistant_message({'content': 'x', 'vendor': 'ignored'}),
                         {'role': 'assistant', 'content': 'x'})

    async def test_same_deepseek_layer_keeps_its_reasoning_for_tool_continuation(self):
        call = {'id': 'deepseek-tool', 'type': 'function',
                'function': {'name': 'search_riftref', 'arguments': '{"kind":"rule"}'}}
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(response(None, tool_calls=[call], reasoning_content='private chain'),
                              response('答案 [1]。'))
        router = ModelRouter('deepseek/deepseek-flash', reasoning_effort='high')
        judge = Judge([], session, 'http://localhost/v1', '', 'deepseek/deepseek-flash',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertEqual(result.body, '答案 [1]。')
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['deepseek/deepseek-flash', 'deepseek/deepseek-flash'])
        assistant = next(message for message in session.calls[1]['json']['messages']
                         if message.get('role') == 'assistant')
        self.assertEqual(assistant['reasoning_content'], 'private chain')
        self.assertNotIn('_reasoning_model', assistant)

    async def test_dispatch_sends_one_answer_after_three_tier_failover(self):
        rule = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(http_error(429), http_error(403), response('第三层裁定 [1]。'))
        bot = qqbot.Bot('mock-app', 'mock-secret', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
            'LLM_FALLBACK_MODELS': 'luna,deepseek'})
        bot.session = session
        bot.send = AsyncMock()
        bot.interactions.append = Mock()
        with patch('qqbot.retrieve_multi_source_evidence', return_value=[rule]), \
             patch('qqbot.can_skip_semantic_recognition', return_value=True):
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'mock-message', 'author': {'user_openid': 'mock-user'},
                'content': '眩晕的单位能移动吗？'}})
        payloads = [call.args[1] for call in bot.send.await_args_list]
        texts = '\n'.join(payload.get('content', payload.get('markdown', {}).get('content', ''))
                           for payload in payloads)
        self.assertEqual(texts.count('第三层裁定'), 1)
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['main', 'luna', 'deepseek'])
        bot.interactions.append.assert_called()

    async def test_classification_failure_tells_user_permission_was_denied(self):
        session = FakeSession(http_error(403, 'private body and secret'),
                              http_error(403, 'private body and secret'))
        bot = qqbot.Bot('mock-app', 'mock-secret', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
            'LLM_FALLBACK_MODEL': 'backup', 'LLM_API_KEY': 'never-print'})
        bot.session = session
        bot.send = AsyncMock()
        bot.interactions.append = Mock()
        with (
            patch('qqbot.retrieve_multi_source_evidence', return_value=[]),
            patch('qqbot.can_skip_semantic_recognition', return_value=True),
            self.assertLogs('model_router', level='WARNING') as captured,
        ):
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'mock-failed-message', 'author': {'user_openid': 'mock-user'},
                'content': '今天天气如何？'}})
        payloads = [call.args[1] for call in bot.send.await_args_list]
        text = '\\n'.join(payload.get('content', '') for payload in payloads)
        self.assertIn('模型服务暂时不可用', text)
        self.assertIn('权限被拒绝', text)
        self.assertNotIn('问题范围', text)
        self.assertNotIn('缩小', text)
        self.assertNotIn('private body', text)
        self.assertNotIn('never-print', text)
        self.assertNotIn('private body', '\\n'.join(captured.output))
        self.assertEqual([call['json']['model'] for call in session.calls], ['main', 'backup'])
        bot.interactions.append.assert_called()

    async def test_four_layer_chain_switches_through_every_backup_and_sticks(self):
        session = FakeSession(http_error(403), http_error(429), http_error(503),
                              response('fourth layer'), response('fourth layer again'),
                              response('new message'))
        first = ModelRouter('primary', fallback_models='backup1,backup2,backup3')
        await first.request(session, 'http://localhost/v1', '', {}, 30)
        await first.request(session, 'http://localhost/v1', '', {}, 30)
        second = ModelRouter('primary', fallback_models='backup1,backup2,backup3')
        await second.request(session, 'http://localhost/v1', '', {}, 30)
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['primary', 'backup1', 'backup2', 'backup3',
                          'backup3', 'primary'])
        self.assertEqual(first.current_index, 3)

    async def test_four_layer_exhaustion_reports_each_layer_and_fields(self):
        session = FakeSession(http_error(403, 'private'), http_error(429, 'private'),
                              http_error(503, 'private'), http_error(400, 'private'))
        router = ModelRouter('primary', fallback_models='backup1,backup2,backup3')
        with self.assertLogs('model_router', level='WARNING') as captured:
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {}, 30)
        failure = caught.exception
        self.assertEqual([call['json']['model'] for call in session.calls],
                         ['primary', 'backup1', 'backup2', 'backup3'])
        self.assertEqual(failure.layers,
                         ((1, 'permission', 403), (2, 'rate_limit', 429),
                          (3, 'service', 503), (4, 'model_unavailable', 400)))
        self.assertEqual(router.failure_fields(), {
            'primary_error': 'permission', 'primary_status': 403,
            'fallback1_error': 'rate_limit', 'fallback1_status': 429,
            'fallback2_error': 'service', 'fallback2_status': 503,
            'fallback3_error': 'model_unavailable', 'fallback3_status': 400})
        message = router.failure_message()
        self.assertEqual(message, '模型服务暂时不可用（主模型：权限被拒绝；备用模型1：请求被限流；'
                                  '备用模型2：服务故障；备用模型3：模型暂不可用），本次无法生成裁定。')
        logs = '\n'.join(captured.output)
        self.assertIn('model reply exhausted attempts=4', logs)
        for role in ('primary=', 'fallback1=', 'fallback2=', 'fallback3='):
            self.assertIn(role, logs)
        self.assertNotIn('private', logs)

    async def test_more_than_three_backups_are_truncated_with_one_warning(self):
        with self.assertLogs('model_router', level='WARNING') as captured:
            chain = normalize_fallback_models('main', 'a,b,c,d,e')
        self.assertEqual(chain, ('a', 'b', 'c'))
        self.assertEqual(MAX_FALLBACK_MODELS, 3)
        self.assertEqual(sum('beyond limit 3' in line for line in captured.output), 1)
        with self.assertNoLogs('model_router', level='WARNING'):
            normalize_fallback_models('main', 'a,b,c,d,e')

    async def test_illegal_effort_maps_to_a_supported_level_for_both_deepseek_layers(self):
        self.assertEqual(coerce_reasoning_effort('opencode-go/deepseek-v4.1-flash', 'medium'),
                         'high')
        self.assertEqual(coerce_reasoning_effort('deepseek/deepseek-flash', 'medium'), 'high')
        self.assertEqual(coerce_reasoning_effort('auto/gpt-6-luna', 'max'), 'xhigh')
        policies, invalid = normalize_reasoning_policies({
            'reply': {'opencode-go/deepseek-v4.1-flash': 'medium',
                      'deepseek/deepseek-flash': 'medium'}})
        self.assertFalse(invalid)
        self.assertEqual(policies, {'reply': {
            'opencode-go/deepseek-v4.1-flash': 'high',
            'deepseek/deepseek-flash': 'high'}})
        session = FakeSession(response('ok'))
        router = ModelRouter('opencode-go/deepseek-v4.1-flash',
                             fallback_models='deepseek/deepseek-flash',
                             reasoning_effort='medium',
                             reasoning_effort_policies=policies)
        await router.request(session, 'http://localhost/v1', '', {}, 30)
        self.assertEqual([call['json']['reasoning_effort'] for call in session.calls],
                         ['high'])

    async def test_model_effort_support_table_is_configurable(self):
        invalid = configure_model_efforts(json.dumps({
            'custom/model': ['low', 'high'],
            'opencode-go/deepseek-v4.1-flash': ['low'],
            'broken/model': ['none']}))
        self.assertTrue(invalid)
        self.assertEqual(coerce_reasoning_effort('custom/model', 'medium'), 'high')
        self.assertEqual(coerce_reasoning_effort('opencode-go/deepseek-v4.1-flash',
                                                 'medium'), 'low')
        configure_model_efforts(None)
        self.assertEqual(coerce_reasoning_effort('opencode-go/deepseek-v4.1-flash',
                                                 'medium'), 'high')

    async def test_four_layer_attempts_and_time_stay_bounded(self):
        now = [0.0]
        class AdvancingSession:
            def __init__(self):
                self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                now[0] += 30.0
                return FakeResponse(error=http_error(503))
        session = AdvancingSession()
        router = ModelRouter('primary', fallback_models='b1,b2,b3',
                             deadline=121.0, clock=lambda: now[0])
        with self.assertLogs('model_router', level='WARNING'):
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {}, 30)
        self.assertEqual(caught.exception.category, 'service')
        self.assertEqual(len(session.calls), 4)
        self.assertLessEqual(now[0], 121.0 + 30.0)
        self.assertTrue(all(call['timeout'].total <= 30.0 for call in session.calls))
        self.assertEqual(router.attempts, 4)

    async def test_four_layer_timeouts_are_truncated_by_deadline_and_reported(self):
        now = [0.0]
        class TimeoutSession:
            def __init__(self):
                self.calls = []
            def post(self, *args, **kwargs):
                self.calls.append(kwargs)
                now[0] += kwargs['timeout'].total
                return FakeResponse(error=asyncio.TimeoutError('private timeout'))
        session = TimeoutSession()
        router = ModelRouter('primary', fallback_models='b1,b2,b3',
                             deadline=100.0, clock=lambda: now[0])
        with self.assertLogs('model_router', level='WARNING') as captured:
            with self.assertRaises(ModelFailure) as caught:
                await router.request(session, 'http://localhost/v1', '', {}, 30)
        failure = caught.exception
        self.assertEqual([call['timeout'].total for call in session.calls],
                         [30.0, 30.0, 30.0, 10.0])
        self.assertEqual(now[0], 100.0)
        self.assertEqual(len(session.calls), 4)
        self.assertEqual(router.attempts, 4)
        self.assertEqual(failure.layers,
                         ((1, 'timeout', None), (2, 'timeout', None),
                          (3, 'timeout', None), (4, 'timeout', None)))
        self.assertEqual(router.failure_fields(), {
            'primary_error': 'timeout', 'fallback1_error': 'timeout',
            'fallback2_error': 'timeout', 'fallback3_error': 'timeout'})
        self.assertEqual(router.failure_message(),
                         '模型服务暂时不可用（主模型：响应超时；备用模型1：响应超时；'
                         '备用模型2：响应超时；备用模型3：响应超时），本次无法生成裁定。')
        logs = '\n'.join(captured.output)
        self.assertIn('model reply exhausted attempts=4', logs)
        self.assertNotIn('private timeout', logs)

    async def test_semantic_budget_for_four_layers_is_bounded_by_deadline(self):
        reserve = qqbot.SEMANTIC_ANSWER_RESERVE_SECONDS
        self.assertEqual(qqbot.semantic_timeout_budget(2, 240.0, 20.0), 40.0)
        self.assertEqual(qqbot.semantic_timeout_budget(4, reserve + 50.0, 20.0), 50.0)
        self.assertEqual(qqbot.semantic_timeout_budget(1, reserve - 1.0, 20.0), 0.0)
        self.assertEqual(qqbot.semantic_timeout_budget(0, 240.0, 20.0), 0.0)

    async def test_reply_all_layers_failed_uses_combined_layered_message(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '规则原文', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(http_error(403), http_error(429), http_error(503),
                              http_error(400))
        router = ModelRouter('primary', fallback_models='b1,b2,b3')
        judge = Judge([], session, 'http://localhost/v1', '', 'primary',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertIn('主模型：权限被拒绝', result.body)
        self.assertIn('备用模型1：请求被限流', result.body)
        self.assertIn('备用模型2：服务故障', result.body)
        self.assertIn('备用模型3：模型暂不可用', result.body)
        self.assertEqual(len(session.calls), 4)

    async def test_reply_all_timeouts_keeps_layered_reason_without_evidence_text(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密不得出现', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(*([asyncio.TimeoutError('private timeout')] * 4))
        router = ModelRouter('primary', fallback_models='b1,b2,b3')
        judge = Judge([], session, 'http://localhost/v1', '', 'primary',
                      search_tool=lambda **kwargs: [], router=router)
        result = await judge.reply('规则问题', initial_evidence=[evidence])
        self.assertIn('主模型：响应超时', result.body)
        self.assertIn('备用模型1：响应超时', result.body)
        self.assertIn('备用模型2：响应超时', result.body)
        self.assertIn('备用模型3：响应超时', result.body)
        self.assertNotIn('卡面原文秘密', result.body)
        self.assertIn('参考资料：[1]', result.body)
        self.assertEqual(result.references[0]['title'], '规则 424.1')
        self.assertEqual(result.references[0]['url'], 'https://riftref.org/zh/424.1')
        self.assertEqual(len(session.calls), 4)

    async def test_dispatch_all_timeouts_sends_one_failure_without_card_text(self):
        evidence = {'kind': 'Rule', 'title': '规则 424.1', 'code': '424.1',
                    'text': '卡面原文秘密不得出现', 'source_url': 'https://riftref.org/zh/424.1'}
        session = FakeSession(*([asyncio.TimeoutError('private timeout')] * 4))
        bot = qqbot.Bot('mock-app', 'mock-secret', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
            'LLM_FALLBACK_MODELS': 'luna,opencode,deepseek'})
        bot.session = session
        bot.send = AsyncMock()
        bot.interactions.append = Mock()
        with patch('qqbot.retrieve_multi_source_evidence', return_value=[evidence]), \
             patch('qqbot.can_skip_semantic_recognition', return_value=True):
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'mock-timeout-message', 'author': {'user_openid': 'mock-user'},
                'content': '规则 424.1 怎么处理'}})
        payloads = [call.args[1] for call in bot.send.await_args_list]
        texts = '\n'.join(payload.get('content',
                                      payload.get('markdown', {}).get('content', ''))
                          for payload in payloads)
        self.assertEqual(texts.count('模型服务暂时不可用'), 1)
        self.assertIn('备用模型3：响应超时', texts)
        self.assertNotIn('卡面原文秘密', texts)
        self.assertIn('规则 424.1', texts)
        self.assertIn('https://riftref.org/zh/424.1', texts)
        finish = [call.args[0] for call in bot.interactions.append.call_args_list
                  if call.args[0].get('event') == 'finish'][-1]
        self.assertEqual(finish['primary_error'], 'timeout')
        self.assertEqual(finish['fallback3_error'], 'timeout')

    async def test_dispatch_all_failed_records_layered_fields(self):
        session = FakeSession(http_error(403), http_error(429), http_error(503),
                              http_error(400))
        bot = qqbot.Bot('mock-app', 'mock-secret', [], credentials={
            'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
            'LLM_FALLBACK_MODELS': 'luna,opencode,deepseek'})
        bot.session = session
        bot.send = AsyncMock()
        bot.interactions.append = Mock()
        with patch('qqbot.retrieve_multi_source_evidence', return_value=[]), \
             patch('qqbot.can_skip_semantic_recognition', return_value=True):
            await bot.dispatch({'t': 'C2C_MESSAGE_CREATE', 'd': {
                'id': 'mock-all-failed', 'author': {'user_openid': 'mock-user'},
                'content': '今天天气如何？'}})
        finish = [call.args[0] for call in bot.interactions.append.call_args_list
                  if call.args[0].get('event') == 'finish'][-1]
        self.assertEqual(finish['result'], 'answered')
        self.assertEqual(finish['primary_error'], 'permission')
        self.assertEqual(finish['primary_status'], 403)
        self.assertEqual(finish['fallback1_error'], 'rate_limit')
        self.assertEqual(finish['fallback2_error'], 'service')
        self.assertEqual(finish['fallback3_error'], 'model_unavailable')
        self.assertIn('备用模型3', finish['processed_text'])

    def test_check_output_names_all_four_layers(self):
        output = []
        with patch('qqbot.load_credentials', return_value={'QQ_APP_ID': 'mock',
                                                            'QQ_CLIENT_SECRET': 'never-print'}), \
             patch('qqbot.load_model_config', return_value={
                 'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
                 'LLM_API_KEY': 'never-print',
                 'LLM_FALLBACK_MODELS': ('auto/gpt-6-luna,'
                                         'opencode-go/deepseek-v4.1-flash,'
                                         'deepseek/deepseek-flash'),
                 'LLM_REASONING_EFFORT': 'medium'}), \
             patch('qqbot.Bot.check', new=AsyncMock(return_value=None)), \
             patch('qqbot.asyncio.run', side_effect=lambda coroutine: coroutine.close()), \
             patch('builtins.print', side_effect=lambda *args, **kwargs: output.append(' '.join(map(str, args)))), \
             self.assertLogs('riftref', level='INFO'):
            qqbot.main(['--check'])
        rendered = '\n'.join(output)
        for model in ('main', 'auto/gpt-6-luna', 'opencode-go/deepseek-v4.1-flash',
                      'deepseek/deepseek-flash'):
            self.assertIn(model, rendered)
        self.assertIn('opencode-go/deepseek-v4.1-flash:high', rendered)
        self.assertIn('deepseek/deepseek-flash:high', rendered)
        self.assertNotIn('never-print', rendered)

    def test_check_output_names_fallback_without_exposing_credentials(self):
        output = []
        with patch('qqbot.load_credentials', return_value={'QQ_APP_ID': 'mock',
                                                            'QQ_CLIENT_SECRET': 'never-print'}), \
             patch('qqbot.load_model_config', return_value={
                 'LLM_BASE_URL': 'http://127.0.0.1:3425/v1', 'LLM_MODEL': 'main',
                 'LLM_API_KEY': 'never-print',
                 'LLM_FALLBACK_MODELS': 'auto/gpt-6-luna,deepseek/deepseek-flash',
                 'LLM_REASONING_EFFORT': 'high',
                 'LLM_REASONING_EFFORT_POLICIES': {
                     'classify': {'antigravity/gemini-3.8-flash': 'medium',
                                  'auto/gpt-6-luna': 'medium',
                                  'deepseek/deepseek-flash': 'high'},
                     'semantic': {'antigravity/gemini-3.8-flash': 'medium',
                                  'auto/gpt-6-luna': 'medium',
                                  'deepseek/deepseek-flash': 'high'},
                     'reply': {'*': 'high'}}}), \
             patch('qqbot.Bot.check', new=AsyncMock(return_value=None)), \
             patch('qqbot.asyncio.run', side_effect=lambda coroutine: coroutine.close()), \
             patch('builtins.print', side_effect=lambda *args, **kwargs: output.append(' '.join(map(str, args)))), \
             self.assertLogs('riftref', level='INFO') as logs:
            qqbot.main(['--check'])
        rendered = '\n'.join(output)
        self.assertIn('auto/gpt-6-luna', rendered)
        self.assertIn('deepseek/deepseek-flash', rendered)
        self.assertIn('推理等级：', rendered)
        self.assertIn('classify=', rendered)
        self.assertIn('QQ 检查成功', rendered)
        self.assertNotIn('never-print', rendered)
        self.assertIn('auto/gpt-6-luna', '\n'.join(logs.output))
        self.assertIn('推理等级', '\n'.join(logs.output))
        self.assertNotIn('never-print', '\n'.join(logs.output))


if __name__ == '__main__':
    unittest.main()
