#!/bin/sh
set -eu
cd /home/riftadmin/riftref-bot
umask 077
mkdir -p napcat/config napcat/qq
if [ ! -f napcat/config/onebot11.json ]; then
  sudo docker run --rm --entrypoint cat \
    mlikiowa/napcat-docker@sha256:b101b8968cc31ae428ec0f8e117386e4ced7773b2d8226ed9f7ddfcec55f1b7e \
    /app/templates/nonebot.json > napcat/config/onebot11.json
  python3 - <<'PY'
import json
from pathlib import Path
config = Path("napcat/config/onebot11.json")
obj = json.loads(config.read_text(encoding="utf-8"))
env = dict(line.split("=", 1) for line in Path("bot.env").read_text().splitlines() if "=" in line)
client = obj["network"]["websocketClients"][0]
client["url"] = "ws://127.0.0.1:8080/onebot/v11/ws"
client["token"] = env["ONEBOT_V11_ACCESS_TOKEN"]
config.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
PY
fi
if [ ! -f napcat/config/webui.json ]; then
  python3 - <<'PY'
import json, secrets
from pathlib import Path
Path("napcat/config/webui.json").write_text(json.dumps({
    "host": "127.0.0.1", "port": 6099, "prefix": "",
    "token": secrets.token_urlsafe(32), "loginRate": 3
}), encoding="utf-8")
PY
fi
sudo docker compose config --quiet
echo "NapCat configuration prepared; container not started."
