#!/bin/sh
set -eu
cd /home/riftadmin/riftref-bot
umask 077
if [ ! -f bot.env ]; then
  python3 - <<'PY'
import secrets
from pathlib import Path
Path("bot.env").write_text(
    "ONEBOT_ACCESS_TOKEN=" + secrets.token_urlsafe(32) + "\n"
    "LLM_BASE_URL=http://127.0.0.1:3425/v1\n"
    "LLM_MODEL=antigravity/gemini-3.8-flash\n"
    "LLM_API_KEY=\n", encoding="utf-8"
)
PY
fi
sudo cp riftref-bot.service /etc/systemd/system/riftref-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now riftref-bot
sudo systemctl is-active riftref-bot
