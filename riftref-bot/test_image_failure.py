import asyncio
import json
import os
import unittest

from websockets.asyncio.client import connect


async def verify_no_duplicate():
    async with connect(
        "ws://127.0.0.1:8080/onebot/v11/ws",
        additional_headers={
            "X-Self-ID": "987654321", "X-Client-Role": "Universal",
            "Authorization": "Bearer " + os.environ["ONEBOT_V11_ACCESS_TOKEN"],
        },
    ) as ws:
        await ws.send(json.dumps({
            "time": 1, "self_id": 987654321, "post_type": "message",
            "message_type": "group", "sub_type": "normal", "message_id": 47,
            "user_id": 12345678, "group_id": 12345678,
            "message": [{"type": "at", "data": {"qq": "987654321"}},
                        {"type": "text", "data": {"text": " 查卡 灼焰飞龙"}}],
            "raw_message": "[CQ:at,qq=987654321] 查卡 灼焰飞龙",
            "font": 0, "sender": {"user_id": 12345678, "nickname": "test"},
        }))
        attempted = False
        request = None
        async for raw in ws:
            request = json.loads(raw)
            if request.get("action") in ("send_group_msg", "send_msg"):
                text = json.dumps(request["params"], ensure_ascii=False)
                if not attempted:
                    assert '"type": "image"' in text
                    attempted = True
                    await ws.send(json.dumps({"status": "failed", "retcode": 100,
                                              "data": None, "echo": request.get("echo")}))
                    await asyncio.sleep(2)
                    break
            await ws.send(json.dumps({"status": "ok", "retcode": 0,
                                      "data": {}, "echo": request.get("echo")}))
        assert attempted, "bot did not attempt the image message"
        return True


class ImageFailureTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_image_is_not_followed_by_text_fallback(self):
        from bot import send_card
        from unittest.mock import AsyncMock, patch

        with patch("bot.matcher.send", new=AsyncMock(side_effect=RuntimeError("send timeout"))) as send, \
             patch("bot.nonebot.logger.warning") as warning:
            await send_card("卡牌说明\n效果文本：\n效果\n更多信息: https://riftref.org/card", ["https://image"])
        send.assert_awaited_once()
        warning.assert_called_once()
