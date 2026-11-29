import asyncio
import json
import os

from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


async def run():
    token = os.environ["ONEBOT_V11_ACCESS_TOKEN"]
    try:
        async with connect(
            "ws://127.0.0.1:8080/onebot/v11/ws",
            additional_headers={"X-Self-ID": "987654321", "Authorization": "Bearer invalid"},
        ):
            raise AssertionError("invalid token accepted")
    except InvalidStatus:
        print("OneBot invalid token rejected: OK")
    async with connect(
        "ws://127.0.0.1:8080/onebot/v11/ws",
        additional_headers={
            "X-Self-ID": "987654321",
            "X-Client-Role": "Universal",
            "Authorization": "Bearer " + token,
        },
    ) as ws:
        await ws.send(json.dumps({
            "time": 1, "self_id": 987654321, "post_type": "meta_event",
            "meta_event_type": "lifecycle", "sub_type": "connect",
        }))
        await ws.send(json.dumps({
            "time": 1, "self_id": 987654321, "post_type": "message",
            "message_type": "group", "sub_type": "normal", "message_id": 42,
            "user_id": 12345678, "group_id": 12345678,
            "message": [{"type": "at", "data": {"qq": "987654321"}},
                        {"type": "text", "data": {"text": " 查卡 灼焰飞龙"}}],
            "raw_message": "[CQ:at,qq=987654321] 查卡 灼焰飞龙",
            "font": 0, "sender": {"user_id": 12345678, "nickname": "test"},
        }))
        while True:
            request = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if request.get("action") in ("send_group_msg", "send_msg"):
                text = json.dumps(request["params"], ensure_ascii=False)
                assert "灼焰飞龙" in text and "riftref.org" in text, text
                assert '"type": "image"' in text and "playloltcg.com" in text, text
                assert text.index('"type": "image"') < text.index("更多信息: https://riftref.org/"), text
                assert text.index('"type": "image"') < text.index("效果文本") < text.index("更多信息:"), text
                await ws.send(json.dumps({"status": "ok", "retcode": 0,
                                          "data": {"message_id": 43}, "echo": request.get("echo")}))
                print("OneBot simulated group mention with card image: OK")
                return
            await ws.send(json.dumps({"status": "ok", "retcode": 0,
                                      "data": {}, "echo": request.get("echo")}))


if __name__ == "__main__":
    asyncio.run(run())
