import asyncio
import json
import os

from websockets.asyncio.client import connect

from referee import Referee


async def run():
    referee = Referee()
    cards = referee.card_candidates("英文 伊泽瑞尔")[2][:20]
    number, card = next((i, c) for i, c in enumerate(cards, 1)
                        if referee.images_for(c, "英文"))
    async with connect(
        "ws://127.0.0.1:8080/onebot/v11/ws",
        additional_headers={
            "X-Self-ID": "987654321", "X-Client-Role": "Universal",
            "Authorization": "Bearer " + os.environ["ONEBOT_V11_ACCESS_TOKEN"],
        },
    ) as ws:
        async def send(text, mention=False, user=12345678):
            message = [{"type": "text", "data": {"text": text}}]
            if mention:
                message.insert(0, {"type": "at", "data": {"qq": "987654321"}})
            await ws.send(json.dumps({
                "time": 1, "self_id": 987654321, "post_type": "message",
                "message_type": "group", "sub_type": "normal", "message_id": 50,
                "user_id": user, "group_id": 12345678, "message": message,
                "raw_message": text, "font": 0,
                "sender": {"user_id": user, "nickname": "test"},
            }))

        async def receive():
            while True:
                request = json.loads(await asyncio.wait_for(ws.recv(), timeout=40))
                await ws.send(json.dumps({
                    "status": "ok", "retcode": 0, "data": {"message_id": 51},
                    "echo": request.get("echo"),
                }))
                if request.get("action") in ("send_group_msg", "send_msg"):
                    return request["params"]["message"]

        await send("查卡 英文 伊泽瑞尔", mention=True)
        result = await receive()
        assert "1." in json.dumps(result, ensure_ascii=False)
        assert not any(segment["type"] == "image" for segment in result)
        await send("0")
        assert "编号无效" in json.dumps(await receive(), ensure_ascii=False)
        await send(str(number))
        result = await receive()
        assert card["publicCode"] in json.dumps(result, ensure_ascii=False)
        images = [s["data"]["file"] for s in result if s["type"] == "image"]
        assert images == referee.images_for(card, "英文")
        assert result[-1]["data"]["text"].startswith("\n更多信息: ")
        await send("查卡 粗鲁的海盗", mention=True)
        result = await receive()
        text = json.dumps(result, ensure_ascii=False)
        assert "当前勘误" in text and "破限系列 勘误汇总" in text
        assert text.index('"type": "image"') < text.index("效果文本") < text.index("更多信息:")
        print("OneBot selection, English image, current errata and message order: OK")


if __name__ == "__main__":
    asyncio.run(run())
