"""Chinese translation of tweet text through the bot's existing model config.

Failures of any kind degrade to ``None`` so the caller can post the English
original.  Source text and API keys are never logged.
"""

import referee

SYSTEM_PROMPT = (
    "你是翻译。把给定的英文推文翻译成简体中文。要求：忠实翻译，不增加、不删减、不评论、不解释；"
    "保留 @用户名、#话题标签、网址、卡牌名和游戏术语的英文原文；保留原有换行与 emoji；"
    "只输出译文，不要任何前后缀。"
)


def translate(text, referee_module=referee):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        (api, key, primary, fallbacks, _local_magpie, configured, valid,
         primary_reasoning) = referee_module.model_service_config()
        if not configured or not valid:
            return None
        body = {
            "temperature": 0,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": text},
            ],
        }
        response = referee_module.request_model_json(
            body, api, key, primary, fallbacks, 60, "translate",
            primary_reasoning=primary_reasoning)
        content = response.data["choices"][0]["message"]["content"]
    except Exception:
        return None
    if not isinstance(content, str) or not content.strip():
        return None
    return content.strip()
