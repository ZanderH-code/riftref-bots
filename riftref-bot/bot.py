import asyncio
import contextvars
import difflib
import io
import json
import os
import re
import shutil
import socket
import time
import urllib.error
import urllib.request
import uuid

from interaction_log import AsyncInteractionLog, utc_now

import card_listing
import nonebot
import referee as referee_module
import schedule_board
from fastapi.responses import JSONResponse
from nonebot.adapters.onebot.v11 import Adapter, Message, MessageEvent, MessageSegment

from referee import (ModelAnswer, ModelErrorAnswer, ModelFailure, Referee, model_failure_fields,
                     model_failure_message, split_reply)
from referee import REPLY_DEADLINE
from riftref_core.bug_report import RecentContextBuffer, parse_bug_command, record_bug_report
from riftref_core.followup import has_followup_cue, is_followup, previous_exchanges

nonebot.init(host="127.0.0.1", port=8080)
nonebot.get_driver().register_adapter(Adapter)
referee = Referee()
matcher = nonebot.on_message(priority=10, block=False)
pending = {}
card_listings = {}
recent_context = RecentContextBuffer()
BUG_REPORT_LOG = os.environ.get("BUG_REPORT_LOG", str(os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs", "bug-reports.jsonl")))
MODEL_TOTAL_TIMEOUT = 600
PROGRESS_NOTICE_SECONDS = 60
PROGRESS_NOTICE = "这个问题比较复杂，还在核对规则，请再稍等。"
model_gate = asyncio.Semaphore(2)
model_deadline = contextvars.ContextVar("model_deadline", default=None)
interaction = contextvars.ContextVar("interaction", default=None)
interaction_log = AsyncInteractionLog()
X_OUTBOX = os.environ.get("X_OUTBOX_DIR") or "/home/ubuntu/riftref-bot/x-outbox"
X_OUTBOX_HEARTBEAT = "x-heartbeat.json"
OUTBOX_INTERVAL = 5
OUTBOX_RETRY_DELAYS = (5, 60, 300)
OUTBOX_MAX_ATTEMPTS = len(OUTBOX_RETRY_DELAYS) + 1
outbox_task = None
outbox_stop = None


def log_event(event, **fields):
    try:
        state = interaction.get()
        if state is not None:
            interaction_log.emit({"event": event, "interaction_id": state["interaction_id"],
                                  "timestamp": utc_now().isoformat().replace("+00:00", "Z"), **fields})
    except Exception:
        pass


def set_interaction(**fields):
    try:
        state = interaction.get()
        if state is not None:
            state.update(fields)
    except Exception:
        pass


def clear_choice(key):
    pending.pop(key, None)
    card_listings.pop(key, None)


def set_pending(key, value):
    card_listings.pop(key, None)
    pending[key] = value


def choice_number(text, options):
    """Return the option number meant by "1", "1." or "1.卡名", else None."""
    match = re.fullmatch(r"([0-9]+)\s*[.．。、)）:：]?\s*(.*)", text, re.S)
    if not match:
        return None
    number, label = int(match.group(1)), match.group(2).strip().casefold()
    if not label:
        return number
    if not 1 <= number <= len(options):
        return None
    card = options[number - 1]
    name, english, code = (str(card.get(k) or "") for k in ("name", "englishName", "publicCode"))
    labels = {name, english, code, f"{name} / {english}", f"{name} / {english} [{code}]"}
    return number if label in {value.casefold() for value in labels} else None


def quotes_choice_prompt(event):
    """Whether the message quotes one of this bot's own confirmation prompts."""
    reply = getattr(event, "reply", None)
    if not reply or not getattr(reply, "message", None):
        return False
    return (str(reply.sender.user_id) == str(event.self_id)
            and re.search(r"分钟内(?:有效|回复编号)", reply.message.extract_plain_text()) is not None)


def message_parts(message):
    if isinstance(message, str):
        return message, []
    text, images = [], []
    for segment in message:
        data = segment.data
        if segment.type == "text":
            text.append(str(data.get("text", "")))
        elif segment.type == "image":
            value = data.get("file") or data.get("url")
            images.append(value if isinstance(value, str) and value.startswith(("https://", "http://")) else "[image]")
    return "".join(text), images


async def send_logged(message, *, unconfirmed_on_error=False):
    state = interaction.get()
    if state is None:
        return await matcher.send(message)
    try:
        state["sequence"] += 1
        sequence = state["sequence"]
        text, images = message_parts(message)
    except Exception:
        sequence, text, images = None, "[message unavailable]", []
    try:
        result = await matcher.send(message)
    except BaseException as error:
        uncertain = unconfirmed_on_error or isinstance(error, asyncio.CancelledError)
        if uncertain:
            set_interaction(result="send_unconfirmed")
        log_event("send", sequence=sequence, text=text, images=images,
                  status="unconfirmed" if uncertain else "failed", error_type=type(error).__name__)
        raise
    message_id = result.get("message_id") if isinstance(result, dict) else None
    if text:
        state.setdefault("_replies", []).append(text[:400])
    log_event("send", sequence=sequence, text=text, images=images,
              status="sent" if message_id is not None else "unconfirmed", message_id=message_id)
    return result


async def with_progress(work):
    """Await a ruling, sending one progress notice when it runs long."""
    task = asyncio.ensure_future(work)
    done, _ = await asyncio.wait({task}, timeout=PROGRESS_NOTICE_SECONDS)
    if not done:
        try:
            await send_logged(PROGRESS_NOTICE)
        except Exception as error:
            nonebot.logger.warning(f"progress notice failed ({type(error).__name__})")
    return await task


def followup_context(event, text):
    """The asker's earlier exchanges when this question depends on them, else []."""
    group_id = getattr(event, "group_id", None)
    chat_key = f"group:{group_id}" if group_id is not None else f"private:{event.user_id}"
    if not is_followup(text):
        return []
    return previous_exchanges(recent_context.snapshot(chat_key, limit=20), event.user_id)


async def run_model_work(function, *args):
    loop = asyncio.get_running_loop()
    deadline = model_deadline.get()
    if deadline is None:
        deadline = loop.time() + MODEL_TOTAL_TIMEOUT
    if model_gate.locked():
        await send_logged("当前规则问题较多，正在排队，请稍等。")
    await asyncio.wait_for(model_gate.acquire(), timeout=max(0, deadline - loop.time()))
    try:
        task = asyncio.create_task(asyncio.to_thread(function, *args))
    except BaseException:
        model_gate.release()
        raise

    def finished(result):
        model_gate.release()
        if not result.cancelled():
            result.exception()

    task.add_done_callback(finished)
    return await asyncio.wait_for(asyncio.shield(task), timeout=max(0, deadline - loop.time()))


def only_choice(candidates):
    """Return the card when every candidate is a printing of the same card."""
    unique = {(card["name"].casefold(), str(card.get("englishName") or "").casefold()) for card in candidates}
    return candidates[0] if len(unique) == 1 else None


def named_before(candidates, followup):
    """Narrow to the card already named in the question being followed up, if exactly one is."""
    named = [card for card in candidates if any(card["name"] in item["question"] for item in followup)]
    return named if named and only_choice(named) else candidates


def replace_card_name(text, name, card):
    replacement = (card.get("englishName") or card["name"]) if name.isascii() else card["name"]
    # Replacing every mention is only safe when the new name does not contain the old one.
    return text.replace(name, replacement, 1 if name in replacement else -1)


async def accept_only_choice(text, name, card):
    await send_logged(f"已将“{name}”理解为「{card['name']} / {card.get('englishName', '')}」；如果不是这张，请用完整卡名重新提问。")
    return replace_card_name(text, name, card)


async def resolve_candidates(text, name, candidates):
    unique = {}
    for card in candidates:
        unique.setdefault((card["name"].casefold(), card.get("englishName", "").casefold()), card)
    choices = list(unique.values())
    if not 1 < len(choices) <= 20:
        return None
    number = await run_model_work(referee.resolve_card_from_context, text, name, choices)
    if number is None or not 0 <= number < len(choices):
        return None
    model_role = getattr(number, "model_role", "primary")
    if model_role != "primary":
        set_interaction(model_role=model_role)
    card = choices[number]
    replacement = (card.get("englishName") or card["name"]) if name.isascii() else card["name"]
    await send_logged(f"根据上下文，将“{name}”理解为「{card['name']} / {card.get('englishName', '')}」。")
    return text.replace(name, replacement, 1)


@nonebot.get_driver().server_app.get("/monitor/health")
async def monitor_health():
    try:
        bots = nonebot.get_bots()
        statuses = await asyncio.gather(*(asyncio.wait_for(bot.get_status(), timeout=5) for bot in bots.values()))
        if statuses and all(status.get("online") is True for status in statuses):
            return JSONResponse({"status": "ok"})
    except Exception:
        pass
    return JSONResponse({"status": "unavailable"}, status_code=503)


def begin_interaction(event, raw_text, processing_type):
    try:
        group_id = getattr(event, "group_id", None)
        state = {"interaction_id": uuid.uuid4().hex, "sequence": 0, "started": time.monotonic(),
                 "chat_type": "group" if group_id is not None else "private", "group_id": group_id,
                 "user_id": getattr(event, "user_id", None), "message_id": getattr(event, "message_id", None),
                 "raw_text": raw_text, "effective_text": raw_text, "processing_type": processing_type,
                 "result": "answered"}
        interaction.set(state)
        log_event("start", **{key: state[key] for key in ("chat_type", "group_id", "user_id", "message_id", "raw_text")})
    except Exception:
        pass


@matcher.handle()
async def handle(event: MessageEvent):
    token = model_deadline.set(asyncio.get_running_loop().time() + MODEL_TOTAL_TIMEOUT)
    reply_token = REPLY_DEADLINE.set(time.monotonic() + MODEL_TOTAL_TIMEOUT)
    interaction_token = interaction.set(None)
    try:
        await handle_message(event)
    except TimeoutError:
        set_interaction(result="timeout")
        await send_logged("本次规则查询等待时间过长，已超时。请稍后重新提问。")
    except Exception as error:
        set_interaction(result="exception", error_type=type(error).__name__)
        raise
    finally:
        try:
            state = interaction.get()
            if state is not None:
                fields = {k: v for k, v in state.items() if k not in ("interaction_id", "sequence", "started", "_replies", "_ruled")}
                fields["duration_ms"] = round((time.monotonic() - state["started"]) * 1000)
                log_event("finish", **fields)
                if state.get("processing_type") != "bug_report":
                    chat_key = f"group:{state['group_id']}" if state.get("group_id") is not None else f"private:{state.get('user_id')}"
                    reply_preview = "\n".join(state.get("_replies") or ())
                    recent_context.record(
                        chat_key,
                        user_id=state.get("user_id"),
                        processing_type=state.get("processing_type", ""),
                        query=state.get("effective_text", ""),
                        reply_preview=reply_preview,
                        # Only rulings can serve as context for a follow-up.
                        result=("replied" if state.get("result") == "answered" and not state.get("_ruled")
                                else state.get("result", "")),
                        duration_ms=fields["duration_ms"],
                    )
        except Exception:
            pass
        interaction.reset(interaction_token)
        model_deadline.reset(token)
        REPLY_DEADLINE.reset(reply_token)


async def handle_message(event: MessageEvent):
    if str(event.user_id) == str(getattr(event, "self_id", "")):
        return
    raw_text = event.get_plaintext()
    text = raw_text.strip()
    now = time.monotonic()
    for expired in [key for key, value in pending.items() if value[0] <= now]:
        clear_choice(expired)
    for expired in [key for key, value in card_listings.items()
                    if value["sent_at"] + card_listing.LISTING_TTL_SECONDS <= now]:
        card_listings.pop(expired, None)
    key = (getattr(event, "group_id", None), event.user_id)
    choice = pending.get(key)
    named_choice = None
    if choice and choice[1] == "question_card":
        named_choice = next((i for i, card in enumerate(choice[3], 1)
                             if text.casefold() in {
                                 str(card.get("name", "")).casefold(),
                                 str(card.get("englishName", "")).casefold(),
                                 str(card.get("publicCode", "")).casefold(),
                             } and text), None)
    number = named_choice if named_choice is not None else (choice_number(text, choice[3]) if choice else None)
    resumed = number is not None
    if resumed:
        _, choice_type, payload, options = choice
        begin_interaction(event, raw_text, "choice")
        selection = {"choice_type": choice_type, "number": number,
                     "original_question": payload[0] if choice_type == "question_card" else None,
                     "original_query": payload if choice_type == "rule" else None}
        if 1 <= number <= len(options):
            selected = options[number - 1]
            selection["selected"] = {k: selected.get(k) for k in ("id", "name", "englishName", "publicCode", "code", "title") if selected.get(k)}
        set_interaction(selection=selection)
        if not 1 <= number <= len(options):
            set_interaction(result="invalid_choice")
            if choice_type == "card":
                await send_logged(f"编号无效，请回复 1 到 {len(options)} 之间的数字，或回复 翻页 页码。")
            else:
                await send_logged(f"编号无效，请回复 1 到 {len(options)} 之间的数字。")
            return
        clear_choice(key)
        if choice_type == "card":
            set_interaction(effective_text=options[number - 1].get("name", text))
            response = await asyncio.to_thread(referee.render_card, options[number - 1], payload)
            await send_card(*response)
            return
        if choice_type == "rule":
            set_interaction(effective_text=payload)
            answer = referee.source(options[number - 1])
            for part in split_reply(answer):
                await send_logged(part)
            return
        question, name = payload
        replacement = (options[number - 1].get("englishName") or options[number - 1]["name"]) if name.isascii() else options[number - 1]["name"]
        single = referee.single_character_card_candidates(question) if len(name) == 1 else None
        if single and single[0] == name:
            start = single[2]
            text = question[:start] + replacement + question[start + len(name):]
        else:
            text = replace_card_name(question, name, options[number - 1])
    else:
        page_match = re.fullmatch(r"(?:翻页\s*([0-9]{1,3})?|下一页)", text)
        if page_match:
            listing_choice = pending.get(key)
            listing = card_listings.get(key)
            if listing is None or listing_choice is None or listing_choice[1] != "card":
                card_listings.pop(key, None)
                if not event.is_tome():
                    return
                begin_interaction(event, raw_text, "message")
                await send_logged("没有可翻页的候选列表（可能已过期），请重新发送 查卡 卡名。")
                return
            begin_interaction(event, raw_text, "page")
            _, _, language, options = listing_choice
            pages = card_listing.page_count(len(options))
            if page_match.group(1) is None:
                page = listing.get("page", 1) + 1
                if page > pages:
                    await send_logged(f"已经是最后一页（共 {pages} 页），回复 翻页 1 回到第一页。")
                    return
            else:
                page = int(page_match.group(1))
                if page < 1 or page > pages:
                    await send_logged(f"页码无效，共 {pages} 页，请回复 翻页 1 到 翻页 {pages}。")
                    return
            await send_listing(key, language, options, page)
            return
        if not event.is_tome():
            return
        if re.match(r"[0-9]+(?:\s*[.．。、)）:：]|$)", text) and quotes_choice_prompt(event):
            begin_interaction(event, raw_text, "choice")
            set_interaction(result="expired_choice")
            await send_logged("这个选择已过期，或不是由你发起的，请重新发送原来的问题。")
            return
        if getattr(event, "group_id", None) is not None and getattr(event, "reply", None):
            reply_sender = event.reply.sender.user_id
            if str(reply_sender) == str(event.self_id):
                segments = event.original_message
                reply_index = next((i for i, segment in enumerate(segments)
                                    if segment.type == "reply"), -1)
                if not any(segment.type == "at" and str(segment.data.get("qq")) == str(event.self_id)
                           and i != reply_index + 1 for i, segment in enumerate(segments)):
                    return
        schedule_page = schedule_board.match_command(text)
        if schedule_page is not None:
            begin_interaction(event, raw_text, "schedule")
            schedule_reply = await asyncio.to_thread(schedule_board.render_reply, schedule_page)
            await send_logged(schedule_reply)
            return
        bug_detail = parse_bug_command(text)
        if bug_detail is not None:
            begin_interaction(event, raw_text, "bug_report")
            reply_obj = getattr(event, "reply", None)
            quoted = None
            if reply_obj and getattr(reply_obj, "message", None):
                rmsg = reply_obj.message
                qtext = rmsg.extract_plain_text() if hasattr(rmsg, "extract_plain_text") else str(rmsg)
                qtext = qtext.strip()
                if qtext:
                    quoted = {
                        "text": qtext[:1500],
                        "sender_id": str(getattr(getattr(reply_obj, "sender", None), "user_id", "") or ""),
                        "message_id": str(getattr(reply_obj, "message_id", "") or ""),
                    }
            if not bug_detail and not quoted:
                set_interaction(result="usage_hint")
                await send_logged("请在 bug 后写上具体问题描述，或先引用出错的机器人回复再 @机器人 bug 补充说明（例如：@机器人 bug 刚刚那题应先结算阿狸）。")
                return
            gid = getattr(event, "group_id", None)
            chat_key = f"group:{gid}" if gid is not None else f"private:{event.user_id}"
            ctx_snapshot = recent_context.snapshot(chat_key, limit=5)
            data_rev = getattr(referee, "data_revision", None) or getattr(referee, "data_source", "")
            report_id, _ = await asyncio.to_thread(
                record_bug_report,
                log_path=BUG_REPORT_LOG,
                bot="onebot",
                chat_type="group" if gid is not None else "private",
                chat_id=gid if gid is not None else event.user_id,
                user_id=event.user_id,
                message_id=getattr(event, "message_id", None),
                detail=bug_detail,
                quoted=quoted,
                recent_context=ctx_snapshot,
                data_revision=str(data_rev or ""),
            )
            set_interaction(result="recorded", report_id=report_id)
            await send_logged(f"已记录问题反馈（编号 {report_id}），问题描述与近期对话上下文已保存，感谢反馈！")
            return
    if interaction.get() is None:
        begin_interaction(event, raw_text, "message")
    if not text:
        text = "帮助"
    reply = getattr(event, "reply", None)
    # A resumed choice already carries the original question; the quote is our own prompt.
    if not resumed and reply and getattr(reply, "message", None):
        reply_msg = reply.message
        quoted = reply_msg.extract_plain_text() if hasattr(reply_msg, "extract_plain_text") else str(reply_msg)
        quoted = quoted.strip()
        if quoted and quoted not in text:
            text = f"{quoted}\n{text}".strip()
    await asyncio.to_thread(referee.maybe_reload_data)
    set_interaction(effective_text=text)
    card_match = re.match(r"^\s*查卡\s*(.*?)\s*$", text)
    if card_match:
        if interaction.get() and interaction.get().get("processing_type") != "choice":
            set_interaction(processing_type="card")
        query = card_match.group(1)
        language, card_query, cards = await asyncio.to_thread(referee.card_candidates, query)
        suggestion = await asyncio.to_thread(referee.homophone_card_candidates, card_query) if card_query and not cards else None
        note = ""
        candidates = []
        guessed = only_choice(suggestion[1]) if suggestion else None
        if guessed:
            cards = [guessed]
        elif suggestion:
            candidates = list(suggestion[1])
            note = "没有找到匹配卡牌，可能是同音错字，请确认："
            set_interaction(result="needs_confirmation")
        elif len(cards) > 1:
            candidates = list(cards)
            set_interaction(result="needs_confirmation")
        if candidates:
            found = len(candidates)
            if found > card_listing.MAX_CANDIDATES:
                overflow = f"（共 {found} 个匹配，仅列出前 50 个，可输入更完整的卡名或编号）"
                note = note + "\n" + overflow if note else overflow
            options = candidates[:card_listing.MAX_CANDIDATES]
            set_pending(key, (time.monotonic() + card_listing.LISTING_TTL_SECONDS,
                              "card", language, options))
            await send_listing(key, language, options, 1, note)
            return
        clear_choice(key)
        if len(cards) == 1:
            responses = [await asyncio.to_thread(referee.render_card, cards[0], language)]
            if guessed:
                responses = [(f"没有找到“{card_query}”，已按同音卡名查询：\n{description}", images)
                             for description, images in responses]
        else:
            responses = await asyncio.to_thread(referee.card_responses, query)
        for description, images in responses:
            await send_card(description, images)
        return
    rule_match = re.match(r"^\s*搜索(?:\s+(.+?)\s*)?$", text)
    query = (rule_match.group(1) or "") if rule_match else None
    if query is not None:
        if interaction.get() and interaction.get().get("processing_type") != "choice":
            set_interaction(processing_type="rule_search")
        if not query:
            await send_logged("请输入规则关键词或编号，例如：搜索 打出、搜索 103.2。")
            return
        message, rules = await asyncio.to_thread(referee.rule_choices, query)
        if rules:
            set_pending(key, (time.monotonic() + 120, "rule", query, rules))
            set_interaction(result="needs_confirmation")
        else:
            clear_choice(key)
        await send_logged(message)
        return
    is_question = text not in ("帮助", "怎么用") and not re.match(r"^(?:FAQ|勘误)(?![\u4e00-\u9fff])", text, re.I)
    if interaction.get() and interaction.get().get("processing_type") != "choice":
        set_interaction(processing_type="question" if is_question else ("help" if text in ("帮助", "怎么用") else "lookup"))
    followup = []
    if is_question:
        await send_logged("收到，正在确认问题范围并查阅资料，请稍等。")
        # A quoted message already supplies the context.
        if not (getattr(event, "reply", None) and not resumed):
            followup = followup_context(event, text)
        # A resumed choice already passed the scope check; a follow-up alone may look off-topic.
        in_scope = True if resumed or (followup and has_followup_cue(text)) else await run_model_work(referee.classify_question, text, True)
        if isinstance(in_scope, ModelFailure):
            if os.environ.get("JUDGE_BRIDGE_URL", "http://127.0.0.1:8092/v1/judge").strip():
                nonebot.logger.warning("local classify failed; proceeding to shared judge bridge")
                in_scope = True
            else:
                set_interaction(result="model_unavailable", **model_failure_fields(in_scope))
                await send_logged("暂时无法确认问题范围：" + model_failure_message(in_scope))
                return
        if isinstance(in_scope, tuple):
            in_scope, model_role = in_scope
            if model_role != "primary":
                set_interaction(model_role=model_role)
        if in_scope is None:
            if os.environ.get("JUDGE_BRIDGE_URL", "http://127.0.0.1:8092/v1/judge").strip():
                nonebot.logger.warning("local classify returned None; proceeding to shared judge bridge")
                in_scope = True
            else:
                set_interaction(result="model_unavailable")
                await send_logged("暂时无法确认问题范围，请稍后重试。")
                return
        if not in_scope:
            set_interaction(result="out_of_scope")
            await send_logged("我只回答符文战场的规则、卡牌、FAQ、勘误和相关裁定问题。")
            return
        card_names = []
        for match in re.finditer(r"<<\s*([^<>]{1,100}?)\s*>>|《\s*([^《》]{1,100}?)\s*》", text):
            card_names.append(((match.group(1) or match.group(2)).strip(), True))
        ignored_starters = {
            "a", "an", "the", "i", "if", "my", "we", "you", "he", "she", "it",
            "what", "when", "where", "who", "why", "how", "does", "is", "are",
            "can", "could", "would", "should", "do", "did", "has", "have",
        }
        for match in re.finditer(
            r"\b[A-Z][A-Za-z'-]*(?:\s+[A-Z][A-Za-z'-]*){1,5}\b",
            text,
        ):
            name = match.group(0).strip()
            if name.split()[0].casefold() not in ignored_starters:
                card_names.append((name, False))
        seen_names = set()
        for name, explicit in card_names:
            if name.casefold() in seen_names:
                continue
            seen_names.add(name.casefold())
            if name in referee.single_character_bases:
                continue
            if name.casefold() in referee.card_by_name or any(
                known.rstrip("!！?？。．").casefold() == name.casefold()
                for known in referee.known_card_names
            ):
                continue
            homophone = referee.homophone_card_candidates(name)
            if homophone and (card := only_choice(homophone[1])):
                text = await accept_only_choice(text, name, card)
                continue
            if homophone:
                candidates = homophone[1][:20]
                set_pending(key, (time.monotonic() + 120, "question_card", (text, name), candidates))
                set_interaction(result="needs_confirmation", effective_text=text)
                choices = "\n".join(f"{i}. {card['name']} / {card.get('englishName', '')} [{card.get('publicCode', '')}]"
                                    for i, card in enumerate(candidates, 1))
                await send_logged(f"没有找到卡牌“{name}”，可能是同音错字，请确认：\n{choices}\n回复编号或完整卡名继续回答（两分钟内有效）。")
                return
            aliases = difflib.get_close_matches(
                name.casefold(), referee.card_by_name.keys(), n=len(referee.card_by_name), cutoff=0.65
            )
            if not explicit and (not aliases or difflib.SequenceMatcher(
                None, name.casefold(), aliases[0]
            ).ratio() < 0.7):
                continue
            candidates = []
            for alias in aliases:
                card = referee.card_by_name[alias]
                if all(card["id"] != candidate["id"] for candidate in candidates):
                    candidates.append(card)
            canonical_names = {card.get("englishName", "").casefold() or card["name"].casefold()
                               for card in candidates}
            if len(canonical_names) == 1 and difflib.SequenceMatcher(
                None, name.casefold(), aliases[0]
            ).ratio() >= 0.9:
                card = candidates[0]
                replacement = (card.get("englishName") or card["name"]) if name.isascii() else card["name"]
                text = text.replace(name, replacement, 1)
                continue
            if candidates:
                resolved = await resolve_candidates(text, name, candidates)
                if resolved is not None:
                    text = resolved
                    continue
                candidates = candidates[:3]
                set_pending(key, (time.monotonic() + 120, "question_card", (text, name), candidates))
                set_interaction(result="needs_confirmation", effective_text=text)
                choices = "\n".join(f"{i}. {card['name']} / {card.get('englishName', '')} [{card.get('publicCode', '')}]"
                                    for i, card in enumerate(candidates, 1))
                await send_logged(f"没有找到卡牌“{name}”，你是否想问：\n{choices}\n回复编号确认（两分钟内有效），或重新提问并提供正确卡名。")
            else:
                clear_choice(key)
                await send_logged(f"没有找到卡牌“{name}”，请核对卡名或提供卡牌编号后重新提问。")
            return
        homophone = referee.homophone_card_candidates(text, embedded=True)
        accepted = set()
        while homophone and homophone[0] not in accepted and (
                card := only_choice(named_before(homophone[1], followup))):
            accepted.add(homophone[0])
            text = await accept_only_choice(text, homophone[0], card)
            homophone = referee.homophone_card_candidates(text, embedded=True)
        if homophone:
            name, candidates = homophone
            candidates = candidates[:20]
            set_pending(key, (time.monotonic() + 120, "question_card", (text, name), candidates))
            set_interaction(result="needs_confirmation", effective_text=text)
            choices = "\n".join(f"{i}. {card['name']} / {card.get('englishName', '')} [{card.get('publicCode', '')}]"
                                for i, card in enumerate(candidates, 1))
            await send_logged(f"“{name}”可能是同音错字，请确认卡牌：\n{choices}\n回复编号或完整卡名继续回答（两分钟内有效）。")
            return
        ambiguous = referee.ambiguous_card_candidates(text)
        resolved_names = set()
        while ambiguous:
            name, candidates = ambiguous
            if name in resolved_names:
                break
            resolved_names.add(name)
            if len(name) == 1:
                break
            card = only_choice(named_before(candidates, followup))
            resolved = (await accept_only_choice(text, name, card) if card
                        else await resolve_candidates(text, name, candidates))
            if resolved is None:
                break
            text = resolved
            ambiguous = referee.ambiguous_card_candidates(text)
        if ambiguous:
            candidates = candidates[:20]
            set_pending(key, (time.monotonic() + 120, "question_card", (text, name), candidates))
            set_interaction(result="needs_confirmation", effective_text=text)
            choices = "\n".join(f"{i}. {card['name']} / {card.get('englishName', '')} [{card.get('publicCode', '')}]"
                                for i, card in enumerate(candidates, 1))
            await send_logged(f"“{name}”可能指多张卡牌，请确认：\n{choices}\n回复编号或完整卡名继续回答（两分钟内有效）。")
            return
        clear_choice(key)
    set_interaction(effective_text=text)
    answer = None
    if is_question:
        bridge_url = os.environ.get("JUDGE_BRIDGE_URL", "http://127.0.0.1:8092/v1/judge").strip()
        if bridge_url:
            def _call_bridge(q_text):
                body_bytes = json.dumps({"question": q_text, "context": followup, "timeout": 225}).encode("utf-8")
                headers = {"Content-Type": "application/json", "Accept": "application/json"}
                payload = referee_module._post_json_keepalive(bridge_url, body_bytes, headers, 230)
                if payload.get("ruling", True):
                    set_interaction(_ruled=True)
                else:
                    set_interaction(result="degraded")
                t = payload.get("text")
                if (payload.get("type") != "CitationAnswer"
                        or not isinstance(t, str) or not t.strip()
                        or any(marker in t for marker in (
                            "以下是匹配资料", "以下为本地匹配资料",
                            "没有找到匹配资料", "没有找到可引用的本地资料",
                        ))):
                    return None
                return ModelAnswer(t, "primary")
            try:
                answer = await with_progress(asyncio.to_thread(_call_bridge, text))
                if answer is None:
                    set_interaction(result="model_unavailable")
                    answer = "裁判服务返回异常，请稍后重试。"
            except urllib.error.HTTPError as bridge_http_err:
                nonebot.logger.warning(f"shared judge bridge HTTP {bridge_http_err.code}")
                set_interaction(result="model_unavailable")
                answer = ("问题较复杂，模型推理超时，请稍后重试。"
                          if bridge_http_err.code == 504 else "裁判服务暂时不可用，请稍后重试。")
            except (TimeoutError, socket.timeout):
                nonebot.logger.warning("shared judge bridge timed out (230s)")
                set_interaction(result="model_unavailable")
                answer = "问题较复杂，模型推理超时，请稍后重试。"
            except urllib.error.URLError as bridge_url_err:
                if isinstance(getattr(bridge_url_err, "reason", None), (TimeoutError, socket.timeout)):
                    nonebot.logger.warning("shared judge bridge timed out (230s)")
                    set_interaction(result="model_unavailable")
                    answer = "问题较复杂，模型推理超时，请稍后重试。"
                else:
                    nonebot.logger.warning(f"shared judge bridge unavailable ({type(bridge_url_err).__name__})")
                    set_interaction(result="model_unavailable")
                    answer = "裁判服务暂时不可用，请稍后重试。"
            except Exception as bridge_err:
                nonebot.logger.warning(f"shared judge bridge unavailable ({type(bridge_err).__name__})")
                set_interaction(result="model_unavailable")
                answer = "裁判服务暂时不可用，请稍后重试。"
        else:
            answer = await run_model_work(referee.answer, text)
    else:
        answer = await asyncio.to_thread(referee.answer, text)
    if isinstance(answer, ModelErrorAnswer):
        failure = answer.failure
        set_interaction(result="model_unavailable", **model_failure_fields(failure))
    elif isinstance(answer, ModelAnswer) and answer.model_role != "primary":
        set_interaction(model_role=answer.model_role)
    elif answer and ("大模型尚未配置" in answer or "大模型服务暂时不可用" in answer
                     or "大模型地址必须使用 HTTPS" in answer or "知识库检索服务暂时不可用" in answer):
        set_interaction(result="model_unavailable")
    if answer:
        for index, part in enumerate(split_reply(answer)):
            if is_question and index == 0 and getattr(event, "group_id", None) is not None:
                await send_logged(Message(MessageSegment.at(str(event.user_id))) + MessageSegment.text("\n" + part))
            else:
                await send_logged(part)


_UPRIGHT_IMAGE_CACHE = {}
_UPRIGHT_IMAGE_CACHE_MAX = 48


def upright_image(url):
    cached = _UPRIGHT_IMAGE_CACHE.get(url)
    if cached is not None:
        return cached
    from PIL import Image
    request = urllib.request.Request(url, headers={"User-Agent": "riftref-bot"})
    with urllib.request.urlopen(request, timeout=20) as response:
        raw = response.read()
    with Image.open(io.BytesIO(raw)) as image:
        if image.height <= image.width:
            return None
        rotated = image.rotate(90, expand=True)
        if rotated.mode != "RGB":
            rotated = rotated.convert("RGB")
        out = io.BytesIO()
        rotated.save(out, "JPEG", quality=85, optimize=True)
        result = out.getvalue()
    if len(_UPRIGHT_IMAGE_CACHE) >= _UPRIGHT_IMAGE_CACHE_MAX:
        _UPRIGHT_IMAGE_CACHE.pop(next(iter(_UPRIGHT_IMAGE_CACHE)), None)
    _UPRIGHT_IMAGE_CACHE[url] = result
    return result


async def image_segment(url):
    url, _, flag = url.partition("#")
    if flag == "rotate":
        try:
            data = await asyncio.to_thread(upright_image, url)
        except Exception:
            data = None
        if data:
            return MessageSegment.image(data)
    return MessageSegment.image(url)


async def send_card(description, images):
    body, separator, link = description.rpartition("\n更多信息: ")
    header, effect_separator, effects = (body if separator else description).partition("\n效果文本：\n")
    message = Message(MessageSegment.text(header))
    if images:
        segments = await asyncio.gather(*(image_segment(url) for url in images))
        for seg in segments:
            message += seg
    if effect_separator:
        message += MessageSegment.text("\n效果文本：\n" + effects)
    if separator:
        message += MessageSegment.text("\n更多信息: " + link)
    try:
        await send_logged(message, unconfirmed_on_error=True)
    except Exception:
        nonebot.logger.warning("Card image send result was not confirmed; skipping fallback to avoid duplicate card replies")


async def build_mosaic(numbered_cards, language):
    try:
        primary, fallback = ("英文", "中文") if language == "英文" else ("中文", "英文")
        prepared = []
        for number, card in numbered_cards:
            images = referee.images_for(card, primary) or referee.images_for(card, fallback)
            thumb, rotate = card_listing.thumbnail_url(images[0]) if images else (None, False)
            prepared.append((number, thumb, rotate))

        async def download(thumb):
            if not thumb:
                return None
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(card_listing.fetch_thumbnail, thumb, timeout=8),
                    timeout=8,
                )
            except Exception:
                return None

        tasks = [asyncio.ensure_future(download(thumb)) for _, thumb, _ in prepared]
        images = []
        if tasks:
            done, unfinished = await asyncio.wait(tasks, timeout=10)
            for task in unfinished:
                task.cancel()
            for task in tasks:
                if task not in done or task.cancelled():
                    images.append(None)
                    continue
                try:
                    images.append(task.result())
                except Exception:
                    images.append(None)
        entries = [(number, data, rotate)
                   for (number, _, rotate), data in zip(prepared, images)]
        return await asyncio.to_thread(card_listing.compose_mosaic, entries)
    except Exception:
        return None


async def send_listing(key, language, options, page, note=""):
    head, hint = card_listing.listing_text(options, page, language, note)
    mosaic = await build_mosaic(card_listing.page_slice(options, page), language)
    message = Message(MessageSegment.text(head))
    if mosaic:
        message += MessageSegment.image(mosaic)
    message += MessageSegment.text("\n" + hint)
    previous = card_listings.get(key)
    try:
        result = await send_logged(message, unconfirmed_on_error=True)
    except Exception:
        nonebot.logger.warning("Card listing send result was not confirmed; skipping retry to avoid duplicate listings")
        return False
    now = time.monotonic()
    card_listings[key] = {
        "page": page,
        "message_id": result.get("message_id") if isinstance(result, dict) else None,
        "sent_at": now,
    }
    current = pending.get(key)
    if current and current[1] == "card":
        pending[key] = (now + card_listing.LISTING_TTL_SECONDS, "card", current[2], current[3])
    if page > 1 and previous and previous.get("message_id") is not None:
        if now - previous.get("sent_at", now) < card_listing.RECALL_WINDOW_SECONDS:
            await recall_listing(previous["message_id"])
    return True


async def recall_listing(message_id):
    try:
        await recall_message(message_id)
    except Exception as error:
        log_event("recall", status="failed", message_id=message_id, error_type=type(error).__name__)
        return False
    log_event("recall", status="recalled", message_id=message_id)
    return True


async def recall_message(message_id):
    await asyncio.wait_for(nonebot.get_bot().delete_msg(message_id=message_id), timeout=5)


def _outbox_attempts_file(directory, name):
    return os.path.join(directory, ".attempts", name + ".json")


def _outbox_attempt_state(directory, name):
    try:
        with open(_outbox_attempts_file(directory, name), encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return 0, set(), 0.0
        attempts = int(data.get("attempts", 0))
        next_retry_at = float(data.get("next_retry_at", 0.0) or 0.0)
        raw_sent = data.get("sent_groups", [])
        sent_groups = set()
        if isinstance(raw_sent, list):
            for gid in raw_sent:
                if not isinstance(gid, bool):
                    try:
                        val = int(gid)
                        if val > 0:
                            sent_groups.add(val)
                    except (TypeError, ValueError):
                        pass
        return attempts, sent_groups, next_retry_at
    except (OSError, ValueError, TypeError, AttributeError):
        return 0, set(), 0.0


def _outbox_set_attempt_state(directory, name, attempts, sent_groups=(), next_retry_at=0.0):
    path = _outbox_attempts_file(directory, name)
    tmp_path = f"{path}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "attempts": attempts,
            "sent_groups": sorted(sent_groups),
            "next_retry_at": next_retry_at,
        }
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError as error:
        nonebot.logger.warning(f"x outbox failed to persist attempt state for {name}: {type(error).__name__}")
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _outbox_group_ids(item):
    if not isinstance(item, dict):
        return []
    raw_ids = item.get("group_ids")
    if isinstance(raw_ids, list) and raw_ids:
        seen = set()
        result = []
        for raw_gid in raw_ids:
            if isinstance(raw_gid, bool):
                return []
            try:
                gid = int(raw_gid)
            except (TypeError, ValueError):
                return []
            if gid <= 0:
                return []
            if gid not in seen:
                seen.add(gid)
                result.append(gid)
        return result
    group_id = item.get("group_id")
    if isinstance(group_id, bool):
        return []
    try:
        gid = int(group_id)
    except (TypeError, ValueError):
        return []
    return [gid] if gid > 0 else []


def _outbox_clear_attempts(directory, name):
    try:
        os.unlink(_outbox_attempts_file(directory, name))
    except OSError:
        pass


def _outbox_move(directory, subdirectory, path):
    target_directory = os.path.join(directory, subdirectory)
    os.makedirs(target_directory, exist_ok=True)
    shutil.move(path, os.path.join(target_directory, os.path.basename(path)))


_OUTBOX_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")


def _outbox_related_images(directory, name, item=None):
    paths = []
    seen = set()
    for p in _outbox_image_paths(directory, name, item):
        if p not in seen:
            paths.append(p)
            seen.add(p)
    stem = os.path.splitext(name)[0]
    prefix = stem + "-"
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        entries = ()
    for entry in entries:
        lower = entry.lower()
        if not lower.endswith(_OUTBOX_IMAGE_EXTS):
            continue
        if entry.startswith(prefix) or os.path.splitext(entry)[0] == stem:
            full = os.path.join(directory, entry)
            if os.path.isfile(full) and full not in seen:
                paths.append(full)
                seen.add(full)
    return paths


def _outbox_image_paths(directory, name, item):
    paths = []
    seen = set()
    raw_list = item.get("images") if isinstance(item, dict) else None
    if isinstance(raw_list, list):
        for entry in raw_list:
            if not isinstance(entry, str) or not entry.strip():
                continue
            candidate = entry if os.path.isabs(entry) else os.path.join(directory, entry)
            if os.path.isfile(candidate) and candidate not in seen:
                paths.append(candidate)
                seen.add(candidate)
    if not paths:
        single = _outbox_image_path(directory, name, item)
        if single:
            paths.append(single)
    return paths


def _outbox_image_path(directory, name, item):
    candidate = item.get("image") if isinstance(item, dict) else None
    if not isinstance(candidate, str) or not candidate:
        candidate = os.path.join(directory, os.path.splitext(name)[0] + ".jpg")
    elif not os.path.isabs(candidate):
        candidate = os.path.join(directory, candidate)
    if os.path.isfile(candidate):
        return candidate
    fallback = os.path.join(directory, os.path.splitext(name)[0] + ".jpg")
    return fallback if os.path.isfile(fallback) else None


def _outbox_archive(directory, subdirectory, path, item):
    try:
        _outbox_move(directory, subdirectory, path)
    except OSError:
        nonebot.logger.warning(f"x outbox could not archive item: {os.path.basename(path)}")
    for image in _outbox_related_images(directory, os.path.basename(path), item):
        try:
            _outbox_move(directory, subdirectory, image)
        except OSError:
            nonebot.logger.warning(f"x outbox could not archive image: {os.path.basename(image)}")


async def send_outbox_once(bot, directory):
    directory = os.fspath(directory)
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return 0
    sent = 0
    for name in names:
        if not name.endswith(".json") or name == os.path.basename(X_OUTBOX_HEARTBEAT) or name.endswith("-heartbeat.json"):
            continue
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        if os.path.exists(os.path.join(directory, "sent", name)):
            # A restart between sending and archiving must not resend the item.
            dup_item = None
            try:
                with open(path, encoding="utf-8") as handle:
                    dup_item = json.load(handle)
            except (OSError, ValueError):
                dup_item = None
            try:
                os.unlink(path)
            except OSError:
                pass
            for image in _outbox_related_images(directory, name, dup_item):
                try:
                    os.unlink(image)
                except OSError:
                    pass
            _outbox_clear_attempts(directory, name)
            continue
        attempts_so_far, sent_groups, next_retry_at = _outbox_attempt_state(directory, name)
        now = time.time()
        if next_retry_at > now:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                item = json.load(handle)
        except (OSError, ValueError):
            _outbox_archive(directory, "failed", path, None)
            _outbox_clear_attempts(directory, name)
            continue
        target_groups = _outbox_group_ids(item)
        text = item.get("text") if isinstance(item, dict) else None
        if not target_groups or not isinstance(text, str) or not text.strip():
            _outbox_archive(directory, "failed", path, item)
            _outbox_clear_attempts(directory, name)
            continue
        source_url = item.get("source_url")
        if not isinstance(source_url, str):
            source_url = ""
        image_datas = []
        for image in _outbox_image_paths(directory, name, item):
            try:
                with open(image, "rb") as handle:
                    image_datas.append(handle.read())
            except OSError:
                pass
        body_text = text + ("\n" + source_url if source_url else "")
        if image_datas:
            message = Message()
            for img_bytes in image_datas:
                message += MessageSegment.image(img_bytes)
            message += MessageSegment.text("\n" + body_text)
        else:
            message = Message(MessageSegment.text(body_text))
        is_final_attempt = attempts_so_far >= OUTBOX_MAX_ATTEMPTS - 1
        had_error = False
        failed_groups = []
        for gid in target_groups:
            if gid in sent_groups:
                continue
            try:
                await bot.send_group_msg(group_id=gid, message=message)
                sent_groups.add(gid)
                _outbox_set_attempt_state(directory, name, attempts_so_far, sent_groups, next_retry_at)
            except Exception as error:
                if is_final_attempt and image_datas:
                    try:
                        fallback_msg = Message(MessageSegment.text(body_text + "\n（图片发送失败，请查看原频道）"))
                        await bot.send_group_msg(group_id=gid, message=fallback_msg)
                        sent_groups.add(gid)
                        _outbox_set_attempt_state(directory, name, attempts_so_far, sent_groups, next_retry_at)
                        nonebot.logger.warning(
                            f"x outbox fell back to text-only for {name} group={gid}: {type(error).__name__}"
                        )
                        continue
                    except Exception:
                        pass
                had_error = True
                failed_groups.append(gid)
                nonebot.logger.warning(
                    f"x outbox send failed for {name} group={gid}: {type(error).__name__} "
                    f"(sent_groups={sorted(sent_groups)})"
                )
        if had_error:
            attempts = attempts_so_far + 1
            if attempts >= OUTBOX_MAX_ATTEMPTS:
                _outbox_archive(directory, "failed", path, item)
                _outbox_clear_attempts(directory, name)
                nonebot.logger.warning(
                    f"x outbox item failed after {attempts} attempts: {name} "
                    f"sent_groups={sorted(sent_groups)} failed_groups={failed_groups}"
                )
            else:
                delay = OUTBOX_RETRY_DELAYS[min(attempts - 1, len(OUTBOX_RETRY_DELAYS) - 1)]
                _outbox_set_attempt_state(directory, name, attempts, sent_groups, now + delay)
                nonebot.logger.warning(
                    f"x outbox item send attempt {attempts} failed: {name} "
                    f"next_retry_in={delay}s sent_groups={sorted(sent_groups)} failed_groups={failed_groups}"
                )
            continue
        _outbox_archive(directory, "sent", path, item)
        _outbox_clear_attempts(directory, name)
        sent += 1
    return sent


async def _outbox_loop():
    while outbox_stop is not None and not outbox_stop.is_set():
        try:
            for bot in list(nonebot.get_bots().values()):
                try:
                    await send_outbox_once(bot, X_OUTBOX)
                except Exception:
                    nonebot.logger.warning("x outbox send cycle failed")
        except Exception:
            nonebot.logger.warning("x outbox loop failed")
        try:
            await asyncio.wait_for(outbox_stop.wait(), timeout=OUTBOX_INTERVAL)
        except asyncio.TimeoutError:
            pass


@nonebot.get_driver().on_startup
async def start_outbox_sender():
    global outbox_task, outbox_stop
    if outbox_task is not None and not outbox_task.done():
        return
    outbox_stop = asyncio.Event()
    outbox_task = asyncio.create_task(_outbox_loop())
    nonebot.logger.info(f"x outbox sender started: {X_OUTBOX}")


@nonebot.get_driver().on_shutdown
async def stop_outbox_sender():
    global outbox_task, outbox_stop
    event, task = outbox_stop, outbox_task
    if event is not None:
        event.set()
    if task is not None:
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
        except Exception:
            pass
    outbox_task = None
    outbox_stop = None


class _HealthAccessFilter:
    def filter(self, record):
        msg = record.getMessage()
        return '"/monitor/health' not in msg and 'GET /monitor/health ' not in msg


if __name__ == "__main__":
    import logging
    logging.getLogger("uvicorn.access").addFilter(_HealthAccessFilter())
    nonebot.run()
