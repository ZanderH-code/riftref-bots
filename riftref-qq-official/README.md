# RiftRef QQ 官方机器人裁判助手

独立 QQ 官方机器人：接收群内 @ 和私聊文本，检索本地索引中的 RiftRef 现行规则、FAQ、勘误和 OpenRift 中英文卡牌目录；配置 OpenAI 兼容模型后，针对检索资料生成带来源链接的中文裁定建议。无需连接其他 bot 的代码、服务、配置或会话。每条消息独立处理，没有对话记忆。

仓库内资料是一次抓取的快照，不会自动更新；运行下述更新命令以获取新版本。请在实际使用前核对规则生效日期、FAQ 和勘误的先后关系。模型可能误解局面、漏检规则或错误引用，结论须由玩家或赛事裁判核对原文，不能视为官方裁定。卡牌来自第三方 OpenRift，非 Riot 官方 API；投入使用前自行核对相关资料使用条款。检索支持中文术语以及目录中提供的中文印刷卡名，但覆盖率取决于数据源。

## 安装与配置

需要 Python 3.10+ 和网络。在 QQ 开放平台为独立机器人开通 WebSocket、群聊/单聊和 `GROUP_AND_C2C_EVENT` 权限。

```sh
cd /home/ubuntu/codeproject/riftref-qq-official
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

默认凭据文件为 `~/.config/riftref-qq-official/credentials.env`，可通过 `RIFTREF_CREDENTIALS_FILE` 指定。文件必须属于当前用户，权限不宽于 `0600`（可用 `chmod 600` 设置）。采用 `KEY=VALUE` 格式，支持 `export`、引号和注释；不要提交真实凭据或粘贴至聊天：

```text
QQ_APP_ID=你的机器人AppID
QQ_CLIENT_SECRET=你的机器人ClientSecret
```

模型配置单独放在 `~/.config/riftref-qq-official/model.env`（可用 `RIFTREF_MODEL_FILE` 覆盖），与凭据文件采用相同的当前用户、非符号链接、权限不宽于 `0600` 的安全检查。该文件允许 `LLM_BASE_URL`、`LLM_MODEL` 和可选 `LLM_API_KEY`；环境变量优先。回环 HTTP 服务可以不配 key，其他服务必须使用 HTTPS 并配置 key。可选 `LLM_FALLBACK_MODELS` 按顺序配置最多三个备用模型；`LLM_REASONING_EFFORT` 设置通用推理档位，`LLM_REASONING_EFFORT_POLICIES` 按 classify/semantic/reply 阶段和模型覆盖，`LLM_MODEL_EFFORTS` 可用 JSON 扩展各模型支持的档位（例如 `{"vendor/model":["low","high","max"]}`）。模型不支持的档位会就近映射到合法值；权限拒绝、限流、服务故障、连接失败、单次请求超时和模型不可用都会切换备用层。单层配置下 reply 与机制纠错默认 `max_tokens=12000`，可用运行环境变量 `LLM_REPLY_MAX_TOKENS` 调整（夹在 12000–32768）；单层 reply 单次超时为 150 秒，多层仍为 90 秒；单层对服务故障和单次超时在剩余预算不少于 30 秒时同模型重试一次。模型等待与处理总时限仍为 240 秒。运行环境变量 `RIFTREF_CORE_RULES_MODE=full|off` 控制最终回答是否在 system 最前面注入现行中文核心规则全文，默认 `off`，请求体与 33 之前一致；设为 `full` 可做实验，会注入约 14.8 万字符并显著增加输入 token 和单次耗时。规划 10 题 × 3 轮回归中，`full` 使总一致率从 27/30 降到 24/30（K3 2/3→0/3、K4 2/3→1/3），因此不作为默认。示例本地 Gemini 配置：

```text
LLM_BASE_URL=http://127.0.0.1:3425/v1
LLM_MODEL=antigravity/gemini-3.8-flash
```

```sh
.venv/bin/python qqbot.py --check  # 检查凭据和网关接口
.venv/bin/python qqbot.py          # 前台运行
```

目前支持“查卡 卡名”“搜索 关键词或规则编号”“帮助”和自然语言问题；完整卡名直接查询，简称歧义按名称逐组确认，群内选择候选或续答需再次 @机器人，候选两分钟失效。查卡可加“中文”“英文”“双语”或不区分大小写的 `zh`、`en` 前缀，例如“查卡 双语 灼焰飞龙”。无前缀时含汉字的名称默认中文，英文名默认英文；卡号不含语言线索，因此默认中文，以符合机器人主要中文使用场景。查卡后两分钟内可回复“中文”“英文”或“双语”切换上一张卡，群聊需再次 @机器人；候选选择保留查询语言。回复关联原消息，不按 QQ 号 @提问者。模型等待与处理总时限为 240 秒；群聊每条消息最多被动回复 5 次，单聊最多 4 次，纯文本每段不超过 1800 字节。

可设置 `CARD_BUTTON_MODE=command|callback`，默认 `command`。指令按钮在单聊中直接发送查询，在群聊中插入 @机器人和查询，用户需要点击发送；`callback` 保留互动事件切换路径，实际效果须在平台确认。切换语言也可以手动发送卡面中提供的指令。

有卡图的查卡结果默认尝试通过一条自定义 Markdown 消息同时发送完整卡文、来源和卡图。可设置非敏感环境变量 `CARD_REPLY_MODE=markdown|tuwen|split`，默认 `markdown`；请通过运行环境或 systemd 用户服务的环境配置设置，不要放入凭据或模型配置文件。`tuwen` 是链接卡片，标题最多 50 字符、简介最多 200 字符；`split` 直接使用文字加文件上传图片。Markdown 按钮发送失败时会先重试无按钮 Markdown；按钮暂不可用的状态按群聊和单聊分别在当前进程内缓存 5 分钟，然后重试。Markdown 或图文卡片发送出错会自动降级为分开的文字和 `msg_type=7` 图片，并遵守对应场景的被动回复上限。Markdown 明确报权限错误时，仅在当前进程内按群聊和单聊分别缓存 5 分钟，再自动重试；其他错误不缓存。每次有图查卡会记录实际发送模式和降级错误码，错误消息经过脱敏。上述三种图片消息仅通过模拟验证，真实 QQ 平台效果与权限均待用户被动触发后验证。

环境变量优先于各自配置文件中的同名项。模型接口为 `POST $LLM_BASE_URL/chat/completions`，返回 OpenAI 格式的 `choices[0].message.content`。完整问题和检索到的资料会发给所配置的模型服务商。不要提交凭据或粘贴至聊天。未配置模型时返回匹配原文及链接供查阅；模型最终回答只保留有效证据编号，清除 Markdown 标记并附对应来源；正文分片先发送，来源合并为最后一条消息。问题范围分类失败时会重试一次并安全拒答；本地已命中规则或卡牌时跳过分类。模型不可用、引用无效或无匹配时不会给出无依据裁定。发送 `帮助` 查看使用说明；提问尽量包含卡名、动作、时机及局面。

## 用户服务

服务模板使用本项目的绝对路径和虚拟环境，不在 unit 中写入密钥：

```sh
mkdir -p ~/.config/systemd/user
cp deploy/riftref-qq-official.service ~/.config/systemd/user/riftref-qq-official.service
systemctl --user daemon-reload
systemctl --user enable --now riftref-qq-official.service
systemctl --user status riftref-qq-official.service
journalctl --user -u riftref-qq-official.service -f
systemctl --user stop riftref-qq-official.service
```

状态文件默认位于 `~/.local/state/riftref-qq-official/status.json`，记录 READY 时间和最近错误码。凭据无效、鉴权或权限遭拒及致命网关关闭时进程以 78 退出，服务不会自动重启；修正配置后运行 `systemctl --user restart riftref-qq-official.service`。其他失败仍按服务配置重启。退出登录后用户服务是否继续运行取决于系统的 user manager 和 linger 配置。

## 本地健康与交互记录

`.venv/bin/python qqbot.py --health` 只读取本地资料和状态文件，不连接网络。交互记录保存在 `${XDG_STATE_HOME:-~/.local/state}/riftref-qq-official/interactions/`，目录权限 `0700`、文件 `0600`，默认保留 30 天并受 200 MiB 上限约束。记录使用 QQ 平台 OpenID（不是 QQ 号），包含处理结果和消息编号，不保存问题原文。仍属于敏感用户数据，应限制读取、备份和分享。

本地检索 CLI 示例：

```sh
.venv/bin/python interaction_log.py --openid OPENID --result answered
.venv/bin/python interaction_log.py --keyword 超时
```

## 网站更新通知（可选）

独立通知服务可把 RiftRef 资料同步的新 revision 或本机短消息，作为 QQ 官方机器人主动私聊提醒发给唯一绑定的用户本人。它不修改现有问答路径；通知配置损坏、队列写满或发送失败不会阻止机器人正常回复。

```sh
.venv/bin/python scripts/notify_setup.py init
.venv/bin/python scripts/notify_setup.py status
.venv/bin/python notify_hub.py --check
.venv/bin/python notify_hub.py
```

初始化只把至少 32 字符的本地 API 令牌和至少 20 字符的绑定码写入 `~/.config/riftref-qq-official/notify.env`（权限 `0600`），终端不显示密钥。用编辑器打开该文件读取绑定码，由本人私聊机器人发送 `/通知绑定 <绑定码>`；机器人只保存该次事件的发送者 OpenID，并删除绑定码。之后私聊发送 `/通知` 可被动补发最多 3 条排队通知，仍有剩余时会提示再次发送；普通问题会先补发 1 条，`查卡`、`搜索`、`帮助` 和 `/` 命令不预补发。`reset-bind` 解除绑定并生成新绑定码。

通知服务只监听 `127.0.0.1`，`POST /notify` 使用 Bearer 令牌；队列上限 100 条，本地限频为每 60 秒 20 条、每 UTC 日 1000 条，超限消息排队等待下一次互动。后台主动发送失败后退避 15 分钟，HTTP 入队不受影响。完整 API、状态码、QQ 平台限制和错误码处理见 [docs/notify-api.md](docs/notify-api.md)。用户服务示例为 `deploy/riftref-qq-notify.service`，不会自动安装或启动。默认 `RIFTREF_NOTIFY_ENABLED=0`，需要用户确认后自行启用。本轮只在临时目录和 mock 中验证，未创建真实配置、未发送真实 QQ 通知。

## 从旧版裁判 Bot 迁移

本独立机器人增加了 RiftRef 简中/英文站内索引、规则版本映射与卡牌目录检索；功能差异、未迁移运维组件、数据来源 SHA256 和旧测试对应表见 [MIGRATION.md](docs/MIGRATION.md)。本地搜索不启动旧版 HTTP API。裁定回归数据为 `pending_review` 草稿，不是裁定标准。

## 更新资料

```sh
# 请按 OpenRift 请求提供有联系方法的 User-Agent
export RIFTREF_USER_AGENT='MyRiftRefBot/1.0 (contact@example.com)'
.venv/bin/python refresh_sources.py
systemctl --user restart riftref-qq-official.service
```

更新程序从 RiftRef 规则索引的 current 分组获取核心和赛事规则，从 FAQ、勘误索引获取文章，并从 OpenRift 的免费目录获取英文和简体中文印刷版本。全部下载、解析并通过基本完整性检查后才原子替换 `data/sources.json`；任一来源失败则保留旧文件。联网获取由维护者手动运行；站点页面结构变更可能导致更新失败或索引内容不完整，需抽样核对。索引以段落/规则行切分，相关上下文有可能漏检；FAQ 是按问题切分，引用链接指向文章。卡牌保留印刷英文文本，勘误需要另外核对，索引不保证已自动合并全部勘误。规则文件标题标注生效日期，条目记录源文件更新时间，卡牌记录抓取日期。

可用 `.venv/bin/python refresh_sources.py /absolute/path/sources.json` 指定输出，再设置 `RIFTREF_SOURCES` 指向该文件供机器人读取。格式为 JSON 数组，每项含 `title`、`text`、`version`、`url` 字符串及 `keywords` 字符串数组。中文术语表 `data/glossary.json` 独立维护，逐项标注 OpenRift 中英文卡面对照或非官方译名，更新资料不会覆盖该文件。

运行环境变量 `RIFTREF_DATA_DIR` 可指向外部数据目录，目录内必须同时包含 `cards-catalog.json`、`cards-catalog.zh-CN.json`、`site-search.en.json`、`site-search.zh-CN.json`、`rule-editions.json` 五个文件；`card-aliases.json`、`glossary.json`、`sources.json` 不在外部范围内，继续读内置 `data/`。目录可以是 `current -> versions/<revision>/` 这样的软链接，启动时先解析链接，再只从解析后的目录读取，因此五个文件来自同一 revision。外部文件必须整组存在、可解析且通过基本校验：字典结构与字段、字段类型（卡片 id/name/tags、site-search item 的 kind/href 及可选文本字段、rule-editions 内层对象与 supersedes）、非空 cards/items、cards/items 数量不低于内置对应文件的 50%、单文件不超过 64 MB；通过校验后还会先用外部数据试构建检索与卡牌索引，构建抛异常同样回退。任何一项不合格都整组回退内置数据，不混用版本，并只记录一条包含原因和文件名的 WARNING，不会阻止启动。结果按进程缓存，修改 `current` 后需重启机器人才生效，运行中不热加载。启动日志显示 `资料来源: builtin` 或 `资料来源: external revision=<revision>`；`qqbot.py --health` 输出新增 `data_source`、`data_revision`。切换前可用 `.venv/bin/python scripts/check_data_dir.py <dir>` 预检（参数可以是外部目录或包含 `current` 的暂存目录），脚本会打印真实路径、revision、各文件条数与校验结果，并在该目录下运行 simulate、held-out 和引用对齐；全部通过退出码为 0，否则非 0。本轮只实现支持，未设置 `RIFTREF_DATA_DIR`、未切换任何数据。

## 测试与运行限制

```sh
RIFTREF_INTERACTION_LOG_DIR=$(mktemp -d) .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python scripts/simulate.py
.venv/bin/python scripts/live_model_check.py
```

全量 unittest 和 simulate 使用本机模拟 QQ/model；`live_model_check.py` 会调用已配置的真实模型并 mock 所有 QQ 发送。运行结果以实际检查输出为准。上述检查不代表真实 QQ 消息投递或图片流程已验证。QQ 需自身的账号、权限和审核；单分片、进程内去重及会话恢复，重启后不保留。QQ 可能拒绝未备案链接，发送失败会尝试改写链接后重试，长回复会分段被动回复。当前接收文本消息并可回复文本或卡图，不支持接收图片或频道消息。

任务 32f 的真实回归仅通过测试环境变量使用单层 `group/bot`（`LLM_FALLBACK_MODELS` 显式为空，`LLM_REASONING_EFFORT=high`），未修改生产 `model.env`、drop-in 或默认示例配置。任务 32d/32e 的 `group/deepseek-4.1-flash-auto` → `auto/gpt-6-luna` 两层链已被 32f 指令取代，不再作为最终测试配置。

任务 32g 的真实回归同样只通过测试环境变量使用单层 `group/bot`，未修改生产配置。10 题共 37 次尝试、27 轮有效：Q1–Q3、K1、K2、K4、H6 均为 3/3 一致，K3 为 2/3（一轮给 7、两轮给 8），K5 三轮均为有前提的“可以”，H7 六次尝试均因 240 秒总时限超时记为“样本不足”。本轮没有出现 502（包括推理耗尽输出的空回复），没有单次 150 秒超时，也没有触发重试；无效轮全部是总时限超时。

任务 32h 改为每次工具调用只回传本次检索结果：新证据给全局编号和正文，已出现过的证据只给编号和标题，不再重复正文。真实单轮中 H7、K4 的最终作答请求分别从 479,769/299,302 字符降到 46,529/47,107 字符。10 题真实回归共 32 次尝试、30 轮有效，H7 从 0/6 提升到 3/4，K5 三轮首句均直接答“可以”；无效轮为 1 次总时限超时和 1 次 502 重试后仍失败。K3、K4 各有一轮与人工答案不一致，H7 有一轮可见文本未包含关键前提（该轮回答被 QQ 截断），均未做按题修复。

任务 32i 修复来源占满回复槽位时正文被丢弃、用户只看到“（无回复内容）”的问题。现在最多展示 5 条正文实际引用的来源，按卡牌、关键规则、其他排序，同类型内按引用次数、首次出现位置和编号稳定排序；不足 5 条按实际数量展示，不再为凑数显示未引用勘误。该 5 条上限只作用于最终展示，检索、引用校验和内部证据保持全量。来源合并为至多一条消息并保持原 Markdown/纯文本格式，正文首段优先保留，群聊、单聊和互动回复预算均适用；未展示的引用编号保留在正文并注明还有多少条来源未列出，不会误报链接不可用。10 题真实回归共 34 次尝试、30 轮有效，全部为一条来源消息且不超过 5 条来源，正文均非空；27 轮完整、3 轮被 QQ 回复预算截断。无效轮均为 240 秒总时限超时（K3 两轮、K4 一轮、H7 一轮）。K3 仍为 2/3 给出 8 战力，K4、H7 的前提差异仍需裁判核验，未做按题修复。

任务 32j 处理 group/bot 的 502 空回复：上游把全部输出额度耗在推理上，正文为空（近 12 小时 61 次 502 均为这一原因，输入中位数约 2.45 万 token）。现在 5xx 响应体出现 `spent on reasoning`、`empty reply`、`empty response` 时归类为内部 `empty_reasoning`，用户可见文案仍是“服务故障”；响应体只用于分类，不写日志、不进回复、交互字段或异常消息。单层 `group/bot` 失败后仍最多重试一次（剩余 ≥30 秒）：默认把 `empty_reasoning` 重试降为 `low` 并把 `max_tokens` 提到 32768；`RIFTREF_EMPTY_REASONING_RETRY=tokens` 可保留原档位、只放大输出额度。普通回复仍为 `max_tokens=12000`，既有普通 502/超时重试不变；分类/语义可用既有 `LLM_REASONING_EFFORT_POLICIES` 降档，回复与机制纠错保持 `high`。mock 覆盖分类、两种重试参数、30 秒下限、low/high/max、正文不泄露和额度优先。真实前后对比：基线六长题 18/18 有效、0 次 502；low 模式 18/19 有效、1 次空回复 502 经 `low/32768` 重试恢复（整轮 229.2 秒）；tokens 模式 18/21 有效、0 次空回复、3 次超时无效轮。修复后 10 题 31 次尝试、30 轮有效，一致率 27/30，与基线 27/30 持平（K3 从 1/3 到 2/3，H7 从 3/3 到 2/3）。全量 unittest 440/440，simulate 12/12，held-out TP49/FP0/FN0 且 0 误打断，引用 24/24。

任务 36 把带引用回答改为先发正文、最后发来源：正文分片按原预算发送，来源仍只占一条消息；来源链接被平台拒绝时，正文已送达，来源消息去掉被拒链接行后重试一次并注明 `（引用 [n] 的链接无法发送）`，全部被拒时只发该说明。`scripts/check_reply_order.py` 用 mock QQ 跑 7 道本地/搜索引用题，并用单层 `group/bot` 每问一轮跑 Q2、Q3、K2 和一个英文问题，11/11 均为正文在前、来源在后且 seq 不超预算。全量 unittest 463/463，simulate 12/12，held-out TP49/FP0/FN0 且 0 误打断，引用 24/24。

资料：[RiftRef 规则](https://riftref.org/rules/)、[FAQ](https://riftref.org/faq/)、[勘误](https://riftref.org/errata/)、[OpenRift API](https://openrift.app/developers)、[QQ 官方机器人文档](https://bot.q.qq.com/wiki/develop/api-v2/)。
