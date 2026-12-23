"""Decide when a question leans on the asker's previous one, and carry that context."""
from __future__ import annotations

import datetime as dt
import re

from .format_utils import _PREAMBLE_LINE

FOLLOWUP_WINDOW_SECONDS = 600
MAX_EXCHANGES = 2
_QUESTION_CHARS = 500
_ANSWER_CHARS = 300
_CUE = re.compile(
    r"^\s*(?:那|它|所以|但是|可是|还是(?:刚才|前面|上面|那|这)|(?:还)?(?:是)?没(?:太)?(?:明白|懂|看懂)|不(?:太)?(?:明白|懂)"
    r"|(?:我)?(?:说的是|是说|指的是|的意思是)|我说的|你(?:说|刚)|这个?(?:效果|技能|情况|结论|问题|时候)|这张(?:卡|牌)?|该(?:卡|牌|单位)|这样|这种情况|(?:如果)?反过来)"
    r"|^\s*为什么(?:呢|啊|这样)?[?？]*$|^.{1,14}呢[?？]*$|^\s*(?:还|也)?(?:能|可以|会|算)[^，,]{0,8}吗[?？]*$"
    r"|(?:刚才|刚刚|上面|前面)的?那(?:个|张)"
    r"|(?:刚才|刚刚|上面|前面|上一?(?:个|题|次))的?[^\s，。？?]{0,6}(?:问题|情况|答案|回答|裁定|例子|说的)"
)
_SHORT_CHARS = 25
_CORRECTS = re.compile(r"不是|不对|而是")
_ASKS = re.compile(r"[?？]|吗|呢|么|谁|哪|几|多少|如何|是否|能否|可否|还是|(.)不\1")
_NOT_AN_ANSWER = ("回复编号", "两分钟内", "请稍后重试", "我只回答符文战场", "暂时不可用")


def has_followup_cue(text: str) -> bool:
    """Whether the wording itself points back at an earlier question."""
    return bool(_CUE.search(str(text or "").strip()))


def is_followup(text: str) -> bool:
    """A cue, or a short correction that asks nothing ("单位在战场上，不是在基地里").

    Other short messages are not follow-ups: carrying an unrelated
    earlier question into them would only distract the judge.
    """
    text = str(text or "").strip()
    return bool(text) and (has_followup_cue(text) or (
        len(text) <= _SHORT_CHARS and bool(_CORRECTS.search(text)) and not _ASKS.search(text)))


def headline(reply: str) -> str:
    """The ruling's conclusion line, without acknowledgements or notes."""
    lines = [line.strip() for line in str(reply or "").splitlines() if line.strip()]
    for line in lines:
        if line.startswith("【结论】"):
            return line.removeprefix("【结论】").strip()[:_ANSWER_CHARS]
    for line in lines:
        if not _PREAMBLE_LINE.search(line) and not line.startswith(("收到", "当前请求", "当前规则", "已将", "[CQ:at")):
            return line[:_ANSWER_CHARS]
    return ""


def previous_exchanges(entries, user_id, now=None) -> list[dict]:
    """The asker's own recent answered questions, oldest first."""
    now = now or dt.datetime.now(dt.timezone.utc)
    found = []
    for entry in entries:
        if (str(entry.get("user_id") or "") != str(user_id or "") or not user_id
                or entry.get("processing_type") not in ("question", "choice")
                or entry.get("result") != "answered"):
            continue
        reply = str(entry.get("reply_preview") or "")
        if any(marker in reply for marker in _NOT_AN_ANSWER):
            continue
        try:
            asked = dt.datetime.fromisoformat(str(entry["timestamp"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        question, answer = str(entry.get("query") or "").strip(), headline(reply)
        if question and answer and 0 <= (now - asked).total_seconds() <= FOLLOWUP_WINDOW_SECONDS:
            found.append({"question": question[:_QUESTION_CHARS], "answer": answer})
    return found[-MAX_EXCHANGES:]


def clean_context(value) -> list[dict]:
    """Validate context received over HTTP."""
    if not isinstance(value, list):
        return []
    result = []
    for item in value[-MAX_EXCHANGES:]:
        if not isinstance(item, dict):
            continue
        question, answer = item.get("question"), item.get("answer")
        if isinstance(question, str) and question.strip():
            result.append({"question": question.strip()[:_QUESTION_CHARS],
                           "answer": (answer if isinstance(answer, str) else "").strip()[:_ANSWER_CHARS]})
    return result


def format_context(exchanges) -> str:
    """Prompt block for the judge; earlier answers are never evidence."""
    if not exchanges:
        return ""
    lines = ["【同一玩家刚才的提问】（仅用于理解本题省略的卡牌、局面和指代；与本题无关时忽略。"
             "其中机器人的回答可能有误，不得作为规则依据，也不得引用；本题须重新按资料裁定。）"]
    for exchange in exchanges:
        lines.append("玩家问：" + exchange["question"])
        if exchange["answer"]:
            lines.append("机器人答：" + exchange["answer"])
    return "\n".join(lines)
