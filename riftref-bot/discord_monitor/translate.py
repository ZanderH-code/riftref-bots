"""Chinese translation for Discord card reveal posts via the bot's model config."""

import referee

SYSTEM_PROMPT = (
    "你是《符文战场（Riftbound）》集换式卡牌游戏的新卡发布翻译。"
    "把给定的英文新卡标题或说明忠实翻译成自然、准确的简体中文。"
    "卡牌名称、称号、异画/促销说明都需要翻译成简体中文（英雄联盟角色名按国服官方译名，"
    "如 Singed→辛吉德、Lux→拉克丝、Tryndamere→泰达米尔、Ekko→艾克、Lulu→璐璐、Master Yi→易大师）；"
    "保留原有换行、emoji 和网址；只输出简体中文译文，不要增加任何解释或前后缀。"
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
