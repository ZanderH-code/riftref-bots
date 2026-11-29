import asyncio
import json
import os

from websockets.asyncio.client import connect


async def run():
    async with connect(
        "ws://127.0.0.1:8080/onebot/v11/ws",
        additional_headers={
            "X-Self-ID": "987654321",
            "X-Client-Role": "Universal",
            "Authorization": "Bearer " + os.environ["ONEBOT_V11_ACCESS_TOKEN"],
        },
    ) as ws:
        await ws.send(json.dumps({
            "time": 1, "self_id": 987654321, "post_type": "message",
            "message_type": "group", "sub_type": "normal", "message_id": 43,
            "user_id": 12345678, "group_id": 12345678,
            "message": [{"type": "at", "data": {"qq": "987654321"}},
                        {"type": "text", "data": {"text": " 怎么用"}}],
            "raw_message": "[CQ:at,qq=987654321] 怎么用",
            "font": 0, "sender": {"user_id": 12345678, "nickname": "test"},
        }))
        while True:
            request = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            if request.get("action") in ("send_group_msg", "send_msg"):
                text = json.dumps(request["params"], ensure_ascii=False)
                assert all(x in text for x in ("使用说明", "查卡", "FAQ", "双语")), text
                await ws.send(json.dumps({"status": "ok", "retcode": 0,
                                          "data": {"message_id": 44}, "echo": request.get("echo")}))
                print("OneBot help message: OK")
                return
            await ws.send(json.dumps({"status": "ok", "retcode": 0,
                                      "data": {}, "echo": request.get("echo")}))


if __name__ == "__main__":
    asyncio.run(run())
