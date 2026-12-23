import datetime as dt
import unittest

from riftref_core.followup import (
    clean_context, format_context, has_followup_cue, headline, is_followup, previous_exchanges,
)

NOW = dt.datetime(2026, 12, 23, 12, 0, tzinfo=dt.timezone.utc)


def entry(minutes_ago, query="甲打出时怎么结算", user="1", **fields):
    return {"timestamp": (NOW - dt.timedelta(minutes=minutes_ago)).isoformat(), "user_id": user,
            "processing_type": "question", "result": "answered", "query": query,
            "reply_preview": "收到，请稍等。\n【结论】先结算甲。\n依据", **fields}


class FollowupTest(unittest.TestCase):
    def test_real_followups_are_recognised_and_full_questions_are_not(self):
        for text in ("那如果选择了两个单位但不是瞬息的单位呢", "没太明白，我可以反映暮色玫瑰实验室的效果吗",
                     "我说的龙犬训练师的英文叫Drakehound packmaster", "这个效果和进禁军之墙不是类似的吗",
                     "还是前面沙皇的问题 ，需要有这个判定吗", "为什么", "反过来呢？", "能防守吗", "对手先手的话呢",
                     "该卡能防守吗", "刚才那张卡能防守吗"):
            self.assertTrue(has_followup_cue(text), text)
        for text in ("双足龙额外的跳符文是活跃的还是休眠的", "我使用灼热焦土，选择敌方控制的战场虚空之门，一共可以分配几点伤害",
                     "盖放的祸心陌客被罡风吹回手 祸心陌客的弹手效果还触发吗",
                     # Short but complete: an earlier question would only distract.
                     "眩晕能移动吗", "平局怎么算", "亚索能不能反应", "若如此做和以此的区别是什么", "查询刀妹"):
            self.assertFalse(is_followup(text), text)
        self.assertTrue(is_followup("单位在战场上，不是在基地里"))

    def test_only_the_askers_recent_answers_are_used(self):
        entries = [entry(30, "太旧"), entry(9, "第一问"), entry(5, "别人", user="2"),
                   entry(4, "没答上", result="model_unavailable"), entry(4, "查卡", processing_type="card"),
                   entry(3, "待选", reply_preview="问题中「甲」对应多张卡牌\n请在两分钟内回复编号"),
                   entry(2, "第二问"), entry(1, "第三问", processing_type="choice")]
        found = previous_exchanges(entries, 1, now=NOW)
        self.assertEqual([item["question"] for item in found], ["第二问", "第三问"])
        self.assertEqual(found[0]["answer"], "先结算甲。")
        self.assertEqual(previous_exchanges(entries, None, now=NOW), [])

    def test_headline_skips_notes_and_context_input_is_bounded(self):
        self.assertEqual(headline("本次只按已确认卡牌【甲】作答；若还涉及其他卡牌\n\n会触发两次。"), "会触发两次。")
        self.assertEqual(clean_context("x"), [])
        cleaned = clean_context([{"question": 1}, {"question": "问" * 900, "answer": None}])
        self.assertEqual([len(cleaned[0]["question"]), cleaned[0]["answer"]], [500, ""])
        self.assertEqual(format_context([]), "")
        self.assertIn("不得作为规则依据", format_context(cleaned))


if __name__ == "__main__":
    unittest.main()
