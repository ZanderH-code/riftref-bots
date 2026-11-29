import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch


def link_query(url):
    """Return the q filter from either a plain ?q= link or a compressed ?s=1. link."""
    import base64
    import zlib
    query = urllib.parse.urlsplit(url).query
    if query.startswith("s=1."):
        token = query[4:]
        raw = zlib.decompressobj(-15).decompress(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        return dict(json.loads(raw))["q"]
    return urllib.parse.parse_qs(query)["q"][0]


class SearchApiHttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        cls.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "search_api:app", "--host", "127.0.0.1",
             "--port", str(cls.port)],
            env={**os.environ, "RIFTREF_DATA_DIR": os.path.join(os.path.dirname(__file__), "data")},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.base + "/v1/health", timeout=1).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("search API did not start")

    @classmethod
    def tearDownClass(cls):
        cls.process.terminate()
        cls.process.wait(timeout=5)

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return json.load(response)

    def test_homophone_card_results_are_marked_as_unconfirmed(self):
        params = {"kind": "card", "card_name": "灼焰飞隆"}
        results = self.get("/v1/search?" + urllib.parse.urlencode(params))["results"]
        match = next(item for item in results if item["title"] == "灼焰飞龙")
        self.assertIn("未确认卡名", match["text"])
        params["card_name"] = "灼焰飞龙"
        results = self.get("/v1/search?" + urllib.parse.urlencode(params))["results"]
        self.assertNotIn("同音错字候选", results[0]["text"])
        params["card_name"] = "灼焰飞虎"
        self.assertEqual([], self.get("/v1/search?" + urllib.parse.urlencode(params))["results"])

    def test_movement_card_partial_name_and_core_rules_are_retrievable(self):
        from referee import Referee
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "魅惑",
        }))["results"]
        self.assertTrue(any(item["title"] == "魅惑妖术" and "移动一名敌方单位" in item["text"]
                            for item in results))
        question = "我的天角牧者在战场上，战场待命一个控潮者，对手用魅惑把我的天角牧者魅惑去基地，我可以在天角牧者移动之后，再翻开控潮者把天角牧者移动回战场吗？"
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(question, total_limit=60)
        self.assertTrue({"331.1", "331.2", "323.5", "323.6.a", "448.3.c", "383.3",
                         "383.4.a.2", "337.4", "338.1.a.2", "811.1.b", "811.1.d.1",
                         "811.1.d.3", "811.6", "452"}
                        <= {item.get("code") for item in evidence})

    def test_faq_and_errata_lookup_normalizes_full_card_names_and_codes(self):
        faq_href = "/zh/faq/301fb5e473bf6d7f/#zh-301fb5e473bf6d7f-6a8bc4409ada"
        for name in ("彗 焚心绘华", "彗 - 焚心绘华", "【彗－焚心绘华】", "UNL-080/219"):
            with self.subTest(name=name):
                results = self.get("/v1/search?" + urllib.parse.urlencode({"kind": "faq", "card_name": name}))["results"]
                self.assertTrue(any(item["source_url"].endswith(faq_href) for item in results))
        for name in ("彗星坠击", "阿狸 嫣然狐媚"):
            results = self.get("/v1/search?" + urllib.parse.urlencode({"kind": "faq", "card_name": name}))["results"]
            self.assertFalse(any(item["source_url"].endswith(faq_href) for item in results))
            self.assertFalse(any("阿狸 - 天真绮梦" in item["text"] for item in results))
        for name in ("控潮者", "OGN-199/298"):
            results = self.get("/v1/search?" + urllib.parse.urlencode({"kind": "errata", "card_name": name}))["results"]
            self.assertTrue(any("其他位置" in item["text"] for item in results))

    def test_resource_and_embedded_trigger_evidence_for_hwei_question(self):
        from referee import Referee
        question = "彗移动后触发效果丢弃一张装备牌，我能响应他的活跃符文效果，通过横置符文提取费用吗？"
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(question, total_limit=60)
        self.assertTrue(any(item.get("href", "").endswith("6a8bc4409ada") and item["kind"] == "FAQ" for item in evidence))
        self.assertTrue({"164.2.a", "430.2", "430.3", "388.1.b"} <= {item.get("code") for item in evidence})

    def test_health_is_live(self):
        self.assertEqual("ok", self.get("/v1/health")["status"])

    def test_ruling_regression_drafts_retrieve_required_evidence(self):
        from referee import Referee
        cases = json.loads((Path(__file__).parent / "tests" / "ruling-regression-draft.json")
                           .read_text(encoding="utf-8"))
        bot = Referee()
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            for case in cases:
                with self.subTest(case=case["id"]):
                    self.assertEqual("pending_review", case["status"])
                    evidence = bot.retrieve_multi_source_evidence(case["question"], total_limit=60)
                    for requirement in case["required_evidence"]:
                        self.assertTrue(any(
                            item.get("kind") == requirement["kind"]
                            and (not requirement.get("code") or item.get("code") == requirement["code"])
                            and all(fragment in item.get("text", "") for fragment in requirement.get("contains", []))
                            and item.get("href") == requirement["href"]
                            for item in evidence
                        ), f"{case['id']} missing {requirement}")

    def test_site_index_finds_current_english_core_rulebook(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "q": "英文核心规则", "kind": "site_index",
        }))["results"]
        self.assertTrue(any(item["source_url"] ==
                            "https://riftref.org/pages/riftbound-core-rules-2026-10-09/"
                            for item in results))
        self.assertFalse(any("2026-07-16" in item["source_url"] for item in results))

    def test_site_index_can_find_english_articles(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "q": "Radiance Rules Patch Notes", "kind": "site_index",
        }))["results"]
        self.assertTrue(any(item["kind"] == "Article" for item in results))

    def test_link_question_supplies_site_index_as_model_evidence(self):
        from referee import Referee
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            results = Referee().retrieve_multi_source_evidence("给我英文核心规则的地址")
        self.assertTrue(any(item["href"] == "/pages/riftbound-core-rules-2026-10-09/"
                            for item in results))

    def test_natural_question_retrieves_matching_faq_before_rules(self):
        from referee import Referee
        question = "当我使用了一张卡牌，但其所有效果都无法执行，我是否成功打出了它？"
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(question, total_limit=18)
        self.assertEqual("FAQ", evidence[0]["kind"])
        self.assertIn("所有效果都无法执行", evidence[0]["title"])
        self.assertIn("仍可被打出", evidence[0]["text"])
        self.assertTrue(any(item["kind"] == "Rule" for item in evidence))

    def test_baron_question_retrieves_specific_faq_and_cards(self):
        from referee import Referee
        question = "如果我控制着猎风广场，且场上没有男爵巢穴，我是否能以 [9]和[C][C][C]的费用打出纳什男爵？"
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(question, total_limit=18)
        self.assertTrue(any(item["kind"] == "FAQ" and "猎风广场" in item["text"]
                            and "纳什男爵" in item["text"] for item in evidence))
        self.assertTrue(any(item["kind"] == "Card" and "纳什男爵" in item["title"] for item in evidence))

    def test_champion_legend_shorthand_retrieves_the_legend_card(self):
        from referee import Referee
        bot = Referee()
        for question in ("男枪进攻阿狸的战场，男枪效果和阿狸头的结算顺序是怎样的",
                         "阿狸传奇头的效果是什么？"):
            with self.subTest(question=question), patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
                evidence = bot.retrieve_multi_source_evidence(question, total_limit=60)
                self.assertTrue(any(item["kind"] == "Card" and item["title"] == "九尾妖狐"
                                    and "敌方单位进攻" in item["text"] for item in evidence))
                if "男枪" in question:
                    self.assertTrue(any(item["kind"] == "Card" and "格雷福斯" in item["title"]
                                        for item in evidence))

    def test_champion_without_legend_context_does_not_implicitly_select_legend(self):
        from referee import Referee
        cards = Referee().extract_entities("阿狸进攻时触发什么？")["cards"]
        self.assertFalse(any(card["name"] == "九尾妖狐" for card in cards))

    def test_card_tool_search_uses_champion_tags(self):
        for name in ("阿狸", "Ahri"):
            with self.subTest(name=name):
                results = self.get("/v1/search?" + urllib.parse.urlencode({
                    "kind": "card", "card_name": name, "limit": 10,
                }))["results"]
                self.assertTrue(any(item["title"] == "九尾妖狐" for item in results))
                self.assertTrue(any("阿狸" in item["title"] for item in results))
        for name in ("阿狸头", "传奇头阿狸", "Ahri头"):
            with self.subTest(name=name):
                results = self.get("/v1/search?" + urllib.parse.urlencode({
                    "kind": "card", "card_name": name, "limit": 10,
                }))["results"]
                self.assertTrue(results)
                self.assertTrue(all(item["title"] == "九尾妖狐" for item in results))

    def test_exact_rule_number_returns_current_core_source(self):
        result = self.get("/v1/search?" + urllib.parse.urlencode({"q": "103.2", "kind": "rule"}))
        self.assertTrue(result["results"])
        self.assertTrue(all("核心规则" in item["parentTitle"] for item in result["results"]))
        self.assertTrue(all(item["source_url"].startswith("https://riftref.org/") for item in result["results"]))

    def test_tournament_rules_can_be_searched_by_number_and_keyword(self):
        for query, expected in [({"rule_number": "408.2.b"}, "408.2.b"),
                                ({"q": "协议平局"}, "410")]:
            result = self.get("/v1/search?" + urllib.parse.urlencode({
                "kind": "tournament_rule", **query,
            }))["results"]
            self.assertTrue(any(item["code"] == expected for item in result))
            self.assertTrue(all("赛事规则（10.16生效）" in item["parentTitle"] for item in result))

    def test_rule_choices_distinguish_rulebooks_with_same_number(self):
        from referee import Referee
        text, results = Referee().rule_choices("408.2.b")
        self.assertTrue("赛事规则" in text or any("赛事规则" in item.get("parentTitle", "") for item in results))

    def test_draw_question_fetches_substantive_tournament_rules(self):
        from referee import Referee
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            results = Referee().retrieve_multi_source_evidence("什么情况下会出现平局", total_limit=18)
        codes = {item["code"] for item in results if "赛事规则" in item.get("parentTitle", "")}
        self.assertTrue({"408.2.a", "408.2.b", "410.1", "410.2", "505.6", "701.2.b.3"} <= codes)

    def test_whole_rule_number_returns_exact_current_rule(self):
        result = self.get("/v1/search?" + urllib.parse.urlencode({
            "rule_number": "349", "kind": "rule",
        }))
        self.assertEqual("349", result["results"][0]["code"])
        self.assertTrue(all(item["code"] == "349" or item["code"].startswith("349.")
                            for item in result["results"]))

    def test_rule_keyword_finds_lethal_damage_rules(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "rule", "q": "致命伤害",
        }))["results"]
        self.assertTrue(any(item["code"] == "142.4.b" for item in results))

    def test_card_code_resolves_related_errata(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "errata", "card_name": "SFD-154/221",
        }))["results"]
        self.assertTrue(any("护驾" in item["title"] and "新文本" in item["text"]
                            for item in results))

    def test_card_type_reaches_search_and_model_evidence(self):
        from referee import Referee
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "嚼火者手雷",
        }))["results"]
        self.assertEqual(["单位"], results[0]["card_types"])
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence("嚼火者手雷是什么类型？")
        card = next(item for item in evidence if item["kind"] == "Card")
        self.assertIn("卡牌类型：单位", card["text"])

    def test_card_stats_reach_search_and_model_evidence(self):
        from referee import Referee
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "RAD-060/167",
        }))["results"]
        self.assertIn("能量：8", results[0]["text"])
        self.assertIn("战力：8", results[0]["text"])
        self.assertIn("力量：资料缺失", results[0]["text"])
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().search_knowledge(kind="card", card_name="RAD-060/167")
        self.assertIn("能量：8", evidence[0]["text"])
        self.assertIn("战力：8", evidence[0]["text"])

    def test_domains_and_tags_reach_both_evidence_paths(self):
        from referee import Referee
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "OGN-001/298",
        }))["results"]
        self.assertIn("领域：狂怒 (Fury)", results[0]["text"])
        self.assertIn("标签：龙", results[0]["text"])
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence("灼焰飞龙属于什么领域？")
        card = next(item for item in evidence if item["kind"] == "Card")
        self.assertIn("领域：狂怒 (Fury)", card["text"])
        self.assertIn("标签：龙", card["text"])
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": ""}):
            evidence = Referee().retrieve_multi_source_evidence("灼焰飞龙属于什么领域？")
        card = next(item for item in evidence if item["kind"] == "Card")
        self.assertIn("领域：狂怒 (Fury)", card["text"])
        self.assertIn("标签：龙", card["text"])

    def test_card_effect_keyword_search(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "q": "友方单位", "limit": 10,
        }))["results"]
        self.assertTrue(results)
        self.assertTrue(all("友方单位" in item["text"] for item in results))

    def test_card_filter_page_link_encodes_site_query(self):
        query = '(domain:Order OR domain:Body) type:Unit text:"友方单位"'
        result = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card_search_page", "q": query,
        }))["results"][0]
        url = urllib.parse.urlsplit(result["source_url"])
        self.assertEqual("/zh/cards/", url.path)
        self.assertEqual(query, link_query(result["source_url"]))

    def test_card_discovery_returns_candidates_and_matching_site_filter(self):
        result = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card_search_page", "q": "友方单位|其他友方",
            "domains": "Order,Body,Colorless", "card_type": "Unit", "limit": 10,
        }))["results"]
        self.assertEqual("CardSearch", result[0]["kind"])
        self.assertTrue(any(item["kind"] == "Card" for item in result[1:]))
        query = link_query(result[0]["source_url"])
        self.assertIn("domain:Colorless", query)
        self.assertIn("-domain:Fury", query)
        self.assertIn("type:Unit", query)

    def test_card_discovery_combines_effect_groups_and_pages(self):
        params = {"kind": "card_search_page",
                  "q": "友方单位|其他友方&增益|战力|获得|具有",
                  "domains": "Order,Body,Colorless", "card_type": "Unit", "limit": 10}
        first = self.get("/v1/search?" + urllib.parse.urlencode(params))["results"]
        second = self.get("/v1/search?" + urllib.parse.urlencode({**params, "offset": 9}))["results"]
        query = link_query(first[0]["source_url"])
        self.assertIn('(text:"友方单位" OR text:"其他友方")', query)
        self.assertIn('(text:"增益" OR text:"战力" OR text:"获得" OR text:"具有")', query)
        names = {item["title"] for item in first[1:] + second[1:]}
        self.assertIn("竞技场新人", names)
        self.assertIn("盖伦 剑尉长", names)
        self.assertNotIn("冷血贵族", names)
        self.assertNotIn("食肉蛇藤", names)
        self.assertFalse({item["title"] for item in first[1:]} & {item["title"] for item in second[1:]})

    def test_card_discovery_for_multiple_effects_and_domains(self):
        cases = [
            ("Mind,Colorless", "Spell", "单位&伤害|造成", "彗星坠击"),
            ("Body,Colorless", "Unit", "友方单位&增益|战力", "竞技场新人"),
        ]
        for domains, card_type, query, expected in cases:
            with self.subTest(query=query):
                params = {"kind": "card_search_page", "q": query,
                          "domains": domains, "card_type": card_type, "limit": 10}
                results = self.get("/v1/search?" + urllib.parse.urlencode(params))["results"]
                self.assertIn(expected, {item["title"] for item in results[1:]})

    def test_card_related_material_flags_and_colorless_reach_model(self):
        from referee import Referee, card_domain_and_tags
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            card = Referee().search_knowledge(kind="card", card_name="OGN-023/298")[0]
            colorless = Referee().search_knowledge(kind="card", card_name="OGN-271/298")[0]
        self.assertIn("FAQ：有", card["text"])
        self.assertIn("勘误：有", card["text"])
        self.assertIn("领域：无色 (Colorless)", colorless["text"])
        self.assertIn("勘误：未标记", colorless["text"])
        self.assertIn("FAQ：资料缺失", card_domain_and_tags({}))
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": ""}):
            evidence = Referee().retrieve_multi_source_evidence("来路不明的武器是什么效果？")
        card = next(item for item in evidence if item["kind"] == "Card")
        self.assertIn("FAQ：有", card["text"])
        self.assertIn("勘误：有", card["text"])

    def test_partial_card_name_shows_types_for_all_candidates(self):
        results = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "手雷",
        }))["results"]
        cards = {item["title"]: item["card_types"] for item in results}
        self.assertEqual(["单位"], cards["嚼火者手雷"])
        self.assertIn("曼舞手雷", cards)

    def test_multi_card_evidence_includes_all_cards_and_errata(self):
        from referee import Referee
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(
                "电能震荡，护驾和灵魂折镜如何结算？"
            )
        cards = [item["title"] for item in evidence if item["kind"] == "Card"]
        self.assertTrue(all(any(name in title for title in cards)
                            for name in ("电能震荡", "护驾", "灵魂折镜")))
        self.assertTrue(any(item["kind"] == "Errata" and "护驾" in item["title"]
                            for item in evidence))

    def test_damage_card_retrieves_lethal_damage_and_cleanup(self):
        from referee import Referee
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(
                "护驾、灵魂折镜和电能震荡如何结算？", total_limit=14
            )
        codes = {item.get("code") for item in evidence if item["kind"] == "Rule"}
        self.assertTrue({"142.4.a", "142.4.b", "323.4"}.issubset(codes))

    def test_hidden_card_with_unit_effect_retrieves_location_restrictions(self):
        from referee import Referee
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            evidence = Referee().retrieve_multi_source_evidence(
                "护驾和灵魂折镜如何结算？", total_limit=18
            )
        codes = {item.get("code") for item in evidence if item["kind"] == "Rule"}
        self.assertTrue({"811.1.d.5", "355.2.a", "355.2.b", "185.2.a",
                         "055", "359.3.e.14.b"}.issubset(codes))

    def test_limit_is_bounded(self):
        result = self.get("/v1/search?" + urllib.parse.urlencode({"q": "打出", "limit": 3}))
        self.assertLessEqual(len(result["results"]), 3)

    def test_card_play_scenario_returns_core_rule_chain(self):
        card = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "card", "card_name": "RAD-060/167", "limit": 3,
        }))
        self.assertEqual("Card", card["results"][0]["kind"])
        self.assertIn("亮出", card["results"][0]["text"])
        rules = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "rule", "q": "\u6253\u51fa \u7ed3\u7b97", "limit": 10,
        }))
        codes = {item.get("code") for item in rules["results"]}
        self.assertTrue(codes & {"328", "329", "329.1", "329.2", "337.1", "337.2", "349"})
        self.assertTrue(all("核心规则" in item["parentTitle"] for item in rules["results"]))

    def test_play_search_includes_substantive_play_steps(self):
        rules = self.get("/v1/search?" + urllib.parse.urlencode({
            "kind": "rule", "q": "打出卡牌 结算", "limit": 10,
        }))["results"]
        codes = {item["code"] for item in rules}
        self.assertIn("354", codes)
        self.assertIn("355.1", codes)
        self.assertIn("355.2", codes)
        self.assertIn("337.2", codes)

    def test_bot_combines_card_and_rule_results_from_http_api(self):
        from referee import Referee

        question = (
            "\u4ee5 A \u73a9\u5bb6\u56de\u5408\uff0c\u624b\u724c\u4ec5\u6709\u4e00\u5f20"
            "\u82cd\u7a79\u817e\u86df\uff0c\u573a\u4e0a\u65e0\u5176\u4ed6\u7269\u4ef6\u3002"
            "\u7b80\u8ff0 A \u73a9\u5bb6\u6253\u51fa\u82cd\u7a79\u817e\u86df\u540e\u7684"
            "\u7ed3\u7b97\u6d41\u7a0b\u3002"
        )
        with patch.dict(os.environ, {"RIFTREF_SEARCH_API": self.base}):
            results = Referee().retrieve_multi_source_evidence(question, total_limit=8)
        self.assertIn("Card", {item["kind"] for item in results})
        rules = [item for item in results if item["kind"] == "Rule"]
        self.assertTrue(rules)
        self.assertTrue(any(item.get("code") in {"328", "329", "329.1", "329.2", "337.1", "337.2", "349"}
                            for item in rules))
        self.assertTrue(all("核心规则" in item["parentTitle"] for item in rules))

    def test_case_type_reports_current_absence(self):
        result = self.get("/v1/search?" + urllib.parse.urlencode({"q": "打出", "kind": "case"}))
        self.assertEqual([], result["results"])
        self.assertIn("尚未收录", result["note"])

    def test_rejects_invalid_kind_and_large_limit(self):
        for query in ({"q": "打出", "kind": "other"}, {"q": "打出", "limit": 100}):
            with self.assertRaises(urllib.error.HTTPError):
                self.get("/v1/search?" + urllib.parse.urlencode(query))


class CardPageUrlTest(unittest.TestCase):
    QUERY = ('(domain:Body OR domain:Colorless OR domain:Order) -domain:Calm -domain:Chaos '
             '-domain:Fury -domain:Mind type:Unit (text:"友方单位" OR text:"其他友方") '
             '(text:"增益" OR text:"战力")')

    def test_compressed_link_round_trips(self):
        import base64
        import zlib
        import search_api
        url = search_api.card_page_url([("q", self.QUERY)], compress=True)
        print(url)
        prefix = search_api.SITE + "/zh/cards/?s=1."
        self.assertTrue(url.startswith(prefix))
        token = url[len(prefix):]
        self.assertNotIn("=", token)
        raw = zlib.decompressobj(-15).decompress(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        self.assertEqual(json.loads(raw), [["q", self.QUERY]])
        self.assertLess(len(url), len(search_api.card_page_url([("q", self.QUERY)])))

    def test_falls_back_when_not_shorter(self):
        import search_api
        self.assertEqual(search_api.card_page_url([("q", "a")], compress=True),
                         search_api.card_page_url([("q", "a")]))


class CardErrataTest(unittest.TestCase):
    def test_every_card_flagged_with_errata_carries_current_text(self):
        import search_api
        missing = [c["title"] for c in search_api.CARDS
                   if search_api.CARD_DETAILS.get(c["href"], {}).get("hasErrata")
                   and "当前勘误文本" not in search_api.pack(c)["text"]]
        self.assertEqual([], missing)

    def test_errata_name_with_dash_matches_card_name(self):
        import search_api
        found = search_api.search(q="", kind="errata", card_name="卡尔玛 圣灵之媒", limit=6)
        self.assertTrue(found["results"])


if __name__ == "__main__":
    unittest.main()
