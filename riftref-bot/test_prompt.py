import json
import os
import unittest
import urllib.error
from unittest.mock import patch

from referee import ANSWER_CALL_TIMEOUT, ModelFailure, Referee, SearchUnavailable


class ModelPromptTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Tests clear the environment, which also holds RIFTREF_DATA_DIR.
        cls.bot = Referee()

    def test_prompt_checks_movement_state_and_action_timing(self):
        from referee import RULES_SYSTEM_PROMPT
        for phrase in ("移动前后", "战场控制权", "开环或闭环", "结算链与优先权",
                       "争夺或征服", "待命牌", "该时点合法", "不要假定任一玩家自动获得行动机会"):
            self.assertIn(phrase, RULES_SYSTEM_PROMPT)

    def test_prompt_distinguishes_embedded_triggers_and_resource_timing(self):
        from referee import RULES_SYSTEM_PROMPT
        for phrase in ("先说明并应用其结论与机制", "内嵌式触发", "分别加入结算链", "连续指示",
                       "中间不能插入普通响应", "闭环中拥有优先行动权", "需要支付资源时",
                       "每名玩家主阶段开始及回合结束"):
            self.assertIn(phrase, RULES_SYSTEM_PROMPT)

    def test_empty_review_retries_once_and_uses_successful_retry(self):
        replies = iter(["草稿", "", "复核后的回答"])
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self):
                return json.dumps({"choices": [{"message": {"content": next(replies)}}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", side_effect=lambda *a, **kw: Response()) as model:
            answer = self.bot.ask("规则问题", results=[])
        self.assertIn("复核后的回答", answer)
        self.assertNotIn("复核未完成", answer)
        self.assertEqual(3, model.call_count)

    def test_review_still_empty_after_retry_preserves_warning(self):
        replies = iter(["草稿", "", " "])
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self):
                return json.dumps({"choices": [{"message": {"content": next(replies)}}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", side_effect=lambda *a, **kw: Response()) as model:
            answer = self.bot.ask("规则问题", results=[])
        self.assertIn("复核未完成", answer)
        self.assertIn("草稿", answer)
        self.assertEqual(3, model.call_count)

    def test_prompt_traces_conquest_responses_before_ending_combat(self):
        from referee import RULES_SYSTEM_PROMPT
        for phrase in ("结算征服触发链", "468.6", "468.7", "323.2.a", "466.2.c.2",
                       "466.2.c.3.a", "每场战斗只检查一次"):
            self.assertIn(phrase, RULES_SYSTEM_PROMPT)

    def test_search_rejects_bad_query_without_misreporting_service_outage(self):
        error = urllib.error.HTTPError("http://127.0.0.1", 422, "bad query", {}, None)
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}), \
             patch("urllib.request.urlopen", side_effect=error), \
             self.assertRaises(ValueError):
            self.bot.search_knowledge(kind="card_search_page", domains="Might", card_type="Unit")

    def test_scope_prompt_excludes_deck_recommendations_but_allows_legality(self):
        from referee import RULES_SYSTEM_PROMPT
        self.assertIn("构筑推荐", RULES_SYSTEM_PROMPT)
        self.assertIn("组卡合法性", RULES_SYSTEM_PROMPT)
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", side_effect=OSError()) as request:
            self.bot.classify_question("给我套无敌锐雯构筑")
        prompt = json.loads(request.call_args.args[0].data)["messages"][0]["content"]
        self.assertIn("构筑推荐", prompt)
        self.assertIn("组卡合法性", prompt)

    def test_scope_classifier_distinguishes_allowed_denied_and_unavailable(self):
        bot = self.bot
        class Response:
            def __init__(self, content):
                self.content = content
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {"content": self.content}}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True):
            for content, expected in (("ALLOW", True), ("DENY", False)):
                with self.subTest(content=content), \
                     patch("urllib.request.urlopen", return_value=Response(content)):
                    self.assertIs(expected, bot.classify_question("待检查的问题"))
            with patch("urllib.request.urlopen", return_value=Response("anything else")):
                failure = bot.classify_question("待检查的问题")
            self.assertIsInstance(failure, ModelFailure)
            self.assertEqual("bad_response", failure.kind)

    def test_failed_initial_retrieval_stops_before_model(self):
        bot = self.bot
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test", "RIFTREF_SEARCH_API": "http://127.0.0.1:8091"},
                        clear=True), \
             patch("urllib.request.urlopen", side_effect=TimeoutError()) as request:
            answer = bot.ask("打出如何结算")
        self.assertIn("检索服务", answer)
        self.assertIn("依据不足", answer)
        self.assertEqual(1, request.call_count)

    def test_failed_model_tool_search_stops_instead_of_answering_from_partial_evidence(self):
        bot = self.bot
        tool_call = {"id": "1", "type": "function", "function": {
            "name": "search_riftref", "arguments": '{"kind":"rule","query":"打出"}'}}

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {"tool_calls": [tool_call]}}]}).encode()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()) as model, \
             patch.object(bot, "search_knowledge", side_effect=SearchUnavailable()):
            answer = bot.ask("打出如何结算", results=[{
                "kind": "Rule", "title": "部分资料", "text": "内容", "href": "/partial"}])
        self.assertIn("检索服务", answer)
        self.assertIn("依据不足", answer)
        self.assertEqual(1, model.call_count)

    def test_empty_search_results_remain_distinct_from_service_failure(self):
        bot = self.bot
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"results":[]}'
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            self.assertEqual([], bot.search_knowledge(kind="rule", query="不存在"))

    def test_invalid_search_response_is_a_service_failure(self):
        bot = self.bot
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"results":null}'
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": "http://127.0.0.1:8091"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()), \
             self.assertRaises(SearchUnavailable):
            bot.search_knowledge(kind="rule", query="打出")

    def test_card_disambiguation_requires_valid_choice_and_question_clue(self):
        bot = self.bot
        candidates = [card for card in bot.cards if card["name"] in ("嚼火者手雷", "曼舞手雷")][:2]
        question = "打出 手雷 时，这张单位能造成伤害吗？"

        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {"content": reply}}]}).encode()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            for reply, expected in [
                ('{"choice":1,"clue":"这张单位"}', 0),
                ('```json\n{"choice":1,"clue":"这张单位"}\n```', 0),
                ('{"choice":1,"clue":"手雷"}', None),
                ('{"choice":1,"clue":"不存在的文字"}', None),
                ('{"choice":3,"clue":"这张单位"}', None),
                ('{"choice":0,"clue":""}', None),
                ('not json', None),
            ]:
                with self.subTest(reply=reply):
                    self.assertEqual(expected, bot.resolve_card_from_context(question, "手雷", candidates))

    def test_model_reply_removes_markdown_without_losing_readable_structure(self):
        items = [{"kind": "Rule", "title": "规则 103.2", "text": "内容", "href": "/rule"}]

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                answer = "## 结论\n1. **护驾！**是*法术*。[资料 1]\n2. 保留 2 * 3 的计算。"
                return json.dumps({"choices": [{"message": {"content": answer}}]}).encode()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = self.bot.ask("规则问题", results=items)
        self.assertIn("结论\n1. 护驾！是法术。\n2. 保留 2 * 3 的计算。", answer)
        self.assertNotIn("**", answer)
        self.assertNotIn("##", answer)
        self.assertIn("https://riftref.org/rule", answer)

    def test_selected_card_errata_uses_card_detail_link(self):
        bot = self.bot
        items = [
            {"kind": "Errata", "title": "护驾！", "parentTitle": "勘误",
             "text": "修订文本", "href": "/zh/errata/example"},
            {"kind": "Rule", "title": "规则", "text": "规则内容", "href": "/rule"},
        ]

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "根据勘误后的文本。[资料 1][资料 2]"
                }}]}).encode()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = bot.ask("护驾如何结算", results=items)
        self.assertIn("根据勘误后的文本", answer)
        self.assertIn("/zh/cards/?card=sfd-154-221", answer)
        self.assertNotIn("/zh/errata/example", answer)
        self.assertIn("/rule", answer)

    def test_review_returning_tool_call_preserves_draft(self):
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                message = ({"content": "初步裁定"} if len(requests) == 1 else
                           {"content": None, "tool_calls": [{"id": "unexpected"}]})
                return json.dumps({"choices": [{"message": message}]}).encode()

        def fake_open(request, timeout):
            requests.append(json.loads(request.data))
            return Response()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", fake_open):
            answer = self.bot.ask("规则问题", results=[])
        self.assertIn("初步裁定", answer)
        self.assertIn("复核未完成", answer)
        self.assertNotIn("服务暂时不可用", answer)

    def test_model_timeout_is_extended_and_http_failure_is_logged_safely(self):
        timeouts = []
        error = urllib.error.HTTPError("http://127.0.0.1", 503, "unavailable", {}, None)

        def fail_request(request, timeout):
            timeouts.append(timeout)
            raise error

        with patch.dict(os.environ, {
            "LLM_BASE_URL": "http://127.0.0.1:3425/v1",
            "LLM_MODEL": "test",
            "LLM_API_KEY": "example-key-do-not-log",
        }, clear=True), patch("urllib.request.urlopen", fail_request), \
                self.assertLogs("referee", level="WARNING") as logs:
            answer = self.bot.ask("规则问题", results=[])

        self.assertEqual(timeouts, [ANSWER_CALL_TIMEOUT])
        self.assertIn("503", "\n".join(logs.output))
        self.assertNotIn("example-key-do-not-log", "\n".join(logs.output))
        self.assertIn("大模型服务暂时故障", answer)

    def test_model_review_checks_draft_before_delivery(self):
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                text = "初稿" if len(requests) == 1 else "修订结论"
                return json.dumps({"choices": [{"message": {"content": text}}]}).encode()

        def fake_open(request, timeout):
            requests.append(json.loads(request.data))
            return Response()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", fake_open):
            answer = self.bot.ask("结算问题", results=[])
        self.assertIn("修订结论", answer)
        self.assertIn("初稿", str(requests[-1]["messages"]))
        self.assertIn("合法", str(requests[-1]["messages"][-1]))
        self.assertNotIn("tools", requests[-1])

    def test_sources_follow_model_evidence_selection_and_are_limited(self):
        bot = self.bot
        items = [{"kind": "Rule", "title": f"规则 {i}", "text": f"内容 {i}",
                  "href": f"/rule-{i}"} for i in range(1, 6)]

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "结论（来源参见 [资料 5, 资料 3]）。[资料 4][资料 2]"
                }}]}).encode()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = bot.ask("规则问题", results=items)
        self.assertIn("/rule-5", answer)
        self.assertIn("/rule-3", answer)
        self.assertIn("/rule-4", answer)
        self.assertIn("/rule-2", answer)
        self.assertIn("/rule-1", answer)
        self.assertNotIn("[资料", answer)
        self.assertNotIn("参见", answer)
        self.assertEqual(5, answer.count("https://riftref.org/"))

    def test_card_discovery_search_page_is_kept_in_sources(self):
        bot = self.bot
        items = [{"kind": "CardSearch", "title": "卡牌筛选结果", "text": "候选",
                  "href": "/zh/cards/?q=test"}]
        items.append({"kind": "CardSearch", "title": "另一个卡牌筛选结果", "text": "候选",
                      "href": "/zh/cards/?q=other"})
        items.extend({"kind": "Card", "title": f"卡 {i}", "text": "效果",
                      "href": f"/zh/cards/?card={i}"} for i in range(1, 7))
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "结果。[资料 1][资料 2][资料 3][资料 4][资料 5][资料 6][资料 7][资料 8]"
                }}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = bot.ask("查找卡牌", results=items)
        self.assertIn("/zh/cards/?q=test", answer)
        self.assertNotIn("/zh/cards/?q=other", answer)
        self.assertEqual(1, answer.count("https://riftref.org/"))
        self.assertNotIn("/zh/cards/?card=", answer)

    def test_mixed_card_discovery_and_rules_keep_rule_sources(self):
        items = [
            {"kind": "CardSearch", "title": "卡牌筛选结果", "text": "候选",
             "href": "/zh/cards/?q=test"},
            {"kind": "Card", "title": "卡 A", "text": "效果", "href": "/zh/cards/?card=a"},
            {"kind": "Rule", "title": "规则 103.2", "text": "规则原文", "href": "/rules/103"},
        ]
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "卡 A。规则解释。[资料 1][资料 2][资料 3]"
                }}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = self.bot.ask("找卡并解释规则", results=items)
        self.assertIn("/zh/cards/?q=test", answer)
        self.assertEqual(1, answer.count("https://riftref.org/"))
        self.assertNotIn("/zh/cards/?card=a", answer)

    def test_rules_question_supplies_up_to_five_sources_even_if_model_cited_fewer(self):
        items = [{"kind": "Rule", "title": f"规则 {i}", "text": f"内容 {i}",
                  "href": f"/rule-{i}"} for i in range(1, 8)]
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": "规则裁定。[资料 1]"
                }}]}).encode()
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", return_value=Response()):
            answer = self.bot.ask("规则问题", results=items)
        self.assertEqual(5, answer.count("https://riftref.org/"))
        self.assertIn("/rule-1", answer)
        self.assertIn("/rule-2", answer)
        self.assertIn("/rule-5", answer)
        self.assertNotIn("/rule-6", answer)

    def test_natural_rule_question_uses_model(self):
        bot = self.bot
        with patch.object(bot, "ask", return_value="模型回答") as ask:
            self.assertEqual("模型回答", bot.answer("规则书里的103.2是什么"))
            ask.assert_called_once_with("规则书里的103.2是什么")

    def test_rule_number_ranks_exact_match(self):
        bot = self.bot
        results = bot.search("Rule", "103.2")
        self.assertEqual("103.2", results[0]["code"])
        self.assertTrue(any(item["code"] == "103.2" and "核心规则" in item["parentTitle"]
                            for item in results))

    def test_model_gets_rules_specific_instructions_and_real_evidence(self):
        bot = self.bot
        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, *args):
                return b'{"choices":[{"message":{"content":"insufficient evidence"}}]}'

        def fake_open(request, timeout):
            captured.update(json.loads(request.data))
            return Response()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True):
            with patch("urllib.request.urlopen", fake_open):
                result = bot.ask("103.2")
        prompt = captured["messages"][0]["content"]
        self.assertIn("依据不足", prompt)
        self.assertIn("勘误", prompt)
        self.assertIn("不要粘贴检索资料全文", prompt)
        self.assertIn("https://riftref.org/", captured["messages"][1]["content"])
        self.assertIn("https://riftref.org/", result)
        self.assertNotIn("【检索到的资料】", result)
        self.assertLess(len(result), 1000)

    def test_model_receives_current_full_core_rulebook(self):
        bot = self.bot
        captured = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return b'{"choices":[{"message":{"content":"ok"}}]}'

        def fake_open(request, timeout):
            captured.update(json.loads(request.data))
            return Response()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1",
                                    "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", fake_open):
            bot.ask("规则问题", results=[])
        reference = captured["messages"][0]["content"]
        self.assertIn("107.3.c.", reference)
        self.assertIn("323.6.a.", reference)
        self.assertIn("811.1.d.5.", reference)
        self.assertGreater(len(reference), 100000)

    def test_model_can_iteratively_search_card_errata_and_core_rules(self):
        bot = self.bot
        card_call = {"id": "1", "type": "function", "function": {
            "name": "search_riftref",
            "arguments": json.dumps({"kind": "card", "card_name": "RAD-060/167"}),
        }}
        errata_call = {"id": "2", "type": "function", "function": {
            "name": "search_riftref",
            "arguments": json.dumps({"kind": "errata", "card_name": "RAD-060/167"}),
        }}
        rule_call = {"id": "3", "type": "function", "function": {
            "name": "search_riftref",
            "arguments": json.dumps({"kind": "rule", "query": "打出后的结算", "limit": 6}),
        }}
        replies = [
            {"tool_calls": [card_call]},
            {"tool_calls": [errata_call]},
            {"tool_calls": [rule_call]},
            {"content": "依据规则和卡面简要说明流程。[资料 3][资料 1]"},
            {"content": "依据规则和卡面简要说明流程。[资料 3][资料 1]"},
        ]
        requests = []

        class Response:
            def __init__(self, reply):
                self.reply = reply

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

            def read(self, *args):
                return json.dumps({"choices": [{"message": self.reply}]}).encode()

        def fake_open(request, timeout):
            body = json.loads(request.data)
            requests.append(body)
            return Response(replies.pop(0))

        def fake_search(**kwargs):
            kind = kwargs["kind"]
            return [{
                "kind": {"card": "Card", "errata": "Errata", "rule": "Rule"}[kind],
                "code": kwargs.get("rule_number") or ("RAD-060/167" if kind == "card" else "328"),
                "title": kind,
                "parentTitle": "当前核心规则" if kind == "rule" else kind,
                "text": f"evidence from {kind}",
                "href": f"/{kind}",
            }]

        with patch.dict(os.environ, {
            "LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test",
        }, clear=True), patch("urllib.request.urlopen", fake_open), \
             patch.object(bot, "search_knowledge", side_effect=fake_search) as search:
            answer = bot.ask("RAD-060/167 打出后的结算", results=[])

        self.assertEqual(["card", "errata", "rule"], [call.kwargs["kind"] for call in search.call_args_list])
        self.assertEqual(5, len(requests))
        self.assertIn("tools", requests[0])
        self.assertEqual("tool", requests[1]["messages"][-1]["role"])
        self.assertEqual(1, json.loads(requests[1]["messages"][-1]["content"])["results"][0]["evidence_id"])
        self.assertEqual(3, json.loads(requests[3]["messages"][-1]["content"])["results"][0]["evidence_id"])
        self.assertIn("/card", answer)
        self.assertIn("/errata", answer)
        self.assertIn("/rule", answer)
        self.assertNotIn("evidence from", answer)

    def test_missing_evidence_does_not_call_model(self):
        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True):
            class Response:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return None

                def read(self, *args):
                    return b'{"choices":[{"message":{"content":"\xe4\xbe\x9d\xe6\x8d\xae\xe4\xb8\x8d\xe8\xb6\xb3"}}]}'

            with patch("urllib.request.urlopen", return_value=Response()) as model:
                answer = self.bot.ask("zzzzzzzzzzzz9999999", results=[])
            self.assertIn("依据不足", answer)
            self.assertTrue(json.loads(model.call_args_list[0].args[0].data)["tools"])

    def test_model_finishes_after_search_round_limit(self):
        bot = self.bot
        tool_call = {"id": "1", "type": "function", "function": {
            "name": "search_riftref", "arguments": '{"kind":"rule","query":"打出"}',
        }}
        requests = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                message = {"tool_calls": [tool_call]} if len(requests) <= 4 else {"content": "依据不足"}
                return json.dumps({"choices": [{"message": message}]}).encode()

        def fake_open(request, timeout):
            requests.append(json.loads(request.data))
            return Response()

        with patch.dict(os.environ, {"LLM_BASE_URL": "http://127.0.0.1:3425/v1", "LLM_MODEL": "test"}, clear=True), \
             patch("urllib.request.urlopen", fake_open), patch.object(bot, "search_knowledge", return_value=[]):
            answer = bot.ask("打出", results=[])
        self.assertIn("依据不足", answer)
        self.assertNotIn("tools", requests[-1])


if __name__ == "__main__":
    unittest.main()
