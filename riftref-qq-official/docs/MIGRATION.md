# RiftRef 旧裁判机器人迁移记录

本迁移仅复制旧源码仓库中允许访问的代码/数据，不连接旧 Bot、旧搜索 API 或 OneBot。迁移数据的源路径均为只读仓库 `/home/ubuntu/codeproject/riftref-qq-referee-bot/data/`；运行时只从本仓库 `data/` 加载。核心现行规则同时保留 `sources.json` 快照与当前 RiftRef 简中站内索引，中文规则搜索优先站内索引，再回退来源快照。任何迁移 JSON 缺失或无效会导致导入/启动失败。

## 功能、数据与运维差异

| 类别 | 旧 Bot 能力/资料 | 新官方 QQ Bot 状态 | 说明 |
|---|---|---|---|
| 查卡 | 卡面、卡图、链接 | 适配后迁移 | 站内卡面/来源链接可用；完整中文/英文名和完整/部分编号可直接查询；同一卡统一当前目录主印刷号并列其他编号；卡图上传及 `msg_type=7` 流程依据 v2 参数实现，尚未真实验证 |
| 查卡多候选 | 多匹配编号选择 | 适配后迁移 | 进程内保存两分钟；群内需再次 @机器人，重启后清空 |
| 规则检索 | 关键词、规则编号、核心/赛事分集 | 适配后迁移 | `riftsearch.py` 进程内排序，不提供 HTTP 服务；规则集按 kind 筛选；唯一精确规则编号直接返回原文，不把子条目变成候选；FAQ/勘误保留文章级来源 URL |
| 多来源检索 | 问题原文抽取卡牌/冠军/传奇/规则编号，检索卡面、勘误、FAQ、站内索引并跟进规则引用 | 适配后迁移 | `Referee.retrieve_multi_source_evidence(question, total_limit)` 使用进程内 `riftsearch`；10 道 pending_review 回归题按问题原文检索，所需证据当前 10/10 命中。不是裁定准确性测试 |
| 当前勘误 | 卡牌对应 `[新文本]` | 适配后迁移 | 当前 search module 将标题相同的勘误关联卡牌；复杂别名覆盖待持续抽测 |
| 同音候选 | 卡牌名与 localizedBaseName 的单字同音替换 | 适配后迁移 | “金克斯”会明确提示“金克斯可能是金克丝”；精确名称优先，候选必须确认 |
| 效果文本清洗 | 中文费用/关键词模板和英文符文、资源图标 | 适配后迁移 | 移植 `clean`；覆盖中文法力/符文费用、战力/横置及英文资源符号；相邻能量和符文费用会输出为 `1 Energy and 1 Fury rune` |
| 英雄/传奇别名 | 冠军标签、“男枪”简称、传奇头提及 | 适配后迁移 | 中文目录 `localizedBaseName` 与 `tags` 联合识别；已测试“男枪 + 阿狸头”问题检索得到 RAD-085/167 与 OGN-255/298 |
| LLM 检索工具 | `search_riftref` 多 kind 工具、证据引用/范围约束 | 适配后迁移 | Judge 从独立受保护的 `model.env` 加载 LLM 配置；最终轮禁用工具，校验列表/连续引用/范围并只列有效来源，剔除 Markdown；范围分类每次 35 秒、最多重试一次，本地规则/卡牌已命中时跳过分类 |
| 模型并发与排队 | 同时最多 2 个、排队、总超时 | 适配后迁移 | Semaphore 限制 2；先发被动确认，繁忙时另发排队提示；等待和处理总时限为 240 秒 |
| 回复适配 | 分段、@提问者 | 适配后迁移 | 最多 5 个文本分段并保持 msg_seq；官方群被动回复关联原消息，不使用 QQ 号 @ |
| 图片发送 | OneBot 图片段 | 官方 API 不支持或受限 | 新版尝试官方 v2 文件 URL 上传及 media 消息；真实账号/群图片流程未验证，不宣称可用 |
| OpenAPI/OneBot | 8080 OneBot WS 与 8091 本地 FastAPI | 不迁移（协议替代） | 新服务只连官方 QQ Gateway，不绑定/调用 8080、8091 |
| 数据：卡目录 | `cards-catalog.json` | 已迁移 | SHA256 见下表；源目录只读复制 |
| 数据：简中卡目录 | `cards-catalog.zh-CN.json` | 已迁移 | SHA256 见下表 |
| 数据：英文站内索引 | `site-search.en.json` | 已迁移 | SHA256 见下表 |
| 数据：简中站内索引 | `site-search.zh-CN.json` | 已迁移 | SHA256 见下表；中文规则/FAQ/勘误结果优先 |
| 数据：规则版本映射 | `rule-editions.json` | 已迁移 | SHA256 见下表；筛除 superseded 版本 |
| 回归题库草稿 | pending_review 检索证据题 | 已迁移 | `tests/ruling-regression-draft.json` 只作检索证据夹具，不是标准裁定，也不进入提示词 |
| 交互日志 | 原文、处理结果/类型/耗时、发送序号与状态、图片标记、脱敏、保留和 CLI 时间线 | 适配后迁移 | OpenID；目录 0700、文件 0600；已加载凭据值（长度至少 8）也会脱敏；CLI 支持日期、interaction id、状态和群组筛选；写盘经 `asyncio.to_thread`，清理每实例最多每 5 分钟一次 |
| 健康检查 | 旧服务/HTTP health、外部 monitor | 适配后迁移 | 本地 `qqbot.py --health` 只读状态文件和资料完整性，不连接旧 API |
| 外部健康监控 | `riftref-monitor.timer` / 外部上报 | 不迁移（原因） | endpoint 与密钥属于旧部署；本项目不复制、不读取、不上报 |
| 官方来源监测 | 网站仓库定时扫描、部署密钥 | 不迁移（原因） | 依赖网站仓库和私有部署密钥；新项目沿用维护者手动 `refresh_sources.py` |
| 服务 | 旧 systemd/NapCat/OneBot | 适配后迁移 | 独立 `riftref-qq-official` 用户 unit；不触碰旧 unit、NapCat 或客户端 |

## 迁移数据校验

| 文件（旧仓库 `data/` → 本仓库 `data/`） | SHA256 |
|---|---|
| `cards-catalog.json` | `8e98bfe2a8bce0050e8142421fdc6ccf444b53024b2add05dd66a8479c2ed25f` |
| `cards-catalog.zh-CN.json` | `5ad14c0d1739352d8737998becff51128479deaac9a048ef175c19d9ff1e778c` |
| `site-search.en.json` | `ef7662dbe696598c661fe34980a863d516b9cfe0b8fa8a1272ade88553af5e73` |
| `site-search.zh-CN.json` | `62b75fa13ea199afe5acbc6497ac0348b4d1906d99b52ad023dd93805abc521b` |
| `rule-editions.json` | `f4dea89f7b259848463dd461e8e14f679f72eb218347bafc6cf8d852dd1f5362` |

以上哈希由迁移后本地副本计算，与只读源仓库路径一一对应。`data/glossary.json` 保持本项目独立维护，刷新资料不会覆盖。

## 旧测试迁移台账

下表只统计计划会话清单中逐文件列出的 173 个旧用例；“已覆盖行为”是当前新测试涉及的行为类别数，不代表逐条复制了旧断言。“未迁移数量”按每文件旧用例数减已覆盖行为数计算，因此是保守的未对应数，不把已有的局部行为覆盖冒充为完整迁移。旧套件“约 180 项”与 173 项之间的 7 项没有文件/用例清单，不能分配到各行，未计入下表。

| 旧测试文件 | 旧用例数 | 已覆盖行为数 | 未迁移数量 | 当前新测试及未迁移原因/缺口 |
|---|---:|---:|---:|---|
| `test_messages.py` | 38 | 8 | 30 | `test_official_events.py` 覆盖群/私聊事件、候选隔离与过期、孤立编号、消歧续答、超时去重。其余未对应项仍缺引用消息原文、范围分类、完整卡名选择、多个单字名及英文名纠错的官方事件断言；OneBot 消息/引用协议本身不适用。 |
| `test_prompt.py` | 29 | 2 | 27 | `test_referee_integration.py` 覆盖模型证据引用及工具调用；`test_official_events.py` 覆盖范围分类失败关闭、本地命中跳过分类和排队提示。旧 Bot 提示词内部结构不直接适用官方 QQ 事件层；模型表达和来源策略仍需真实模型抽测。 |
| `test_search_api.py` | 44 | 5 | 39 | `test_migration_search.py` 覆盖 kind、同音、卡名、原问题证据及 10 道题的证据命中。FastAPI 状态码、参数校验、压缩链接和分页属于已移除 HTTP API；站内筛选排序、全部卡牌统计字段及勘误边界仍缺断言。 |
| `test_referee.py` | 17 | 6 | 11 | `test_migration_search.py` 覆盖符号清洗、同音、卡名/别名及来源检索；`查卡 彗`、`查卡 易` 和单字普通查询有上下文回归。完整卡图语言变体、卡面效果在线详情不可用等仍缺覆盖。 |
| `test_combined_retrieval.py` | 14 | 1 | 13 | `test_migration_search.py::test_regression_cases_search_original_question_for_evidence` 覆盖 10 道草稿题的 required evidence。跨引用深度、排序平衡和检索循环上限仍未逐项验证。 |
| `test_selection.py` | 4 | 4 | 0 | `test_official_events.py` 覆盖候选选择、续答和过期；规则编号原文确认、完整卡名确认和印刷语言选择的行为断言仍有缺口，但本行四类旧用例已有对应行为覆盖。 |
| `test_images.py` | 4 | 1 | 3 | `test_official_events.py::test_media_upload_and_send_payload` 覆盖模拟官方媒体 payload。真实账号上传、语言卡图回退和横版旋转未验证或不适用。 |
| `test_interaction_log.py` | 15 | 4 | 11 | `test_interaction_log.py` 覆盖权限/保留、凭据值脱敏和 CLI 时间线过滤。并发 send timeline、原文引用合并、写入故障与清理节流仍缺专门断言；旧 env 文件读取测试因凭据隔离不迁移。 |
| `test_model_queue.py` | 3 | 0 | 3 | `test_official_events.py` 覆盖并发门、排队提示和 msg_seq 连续发送；超时后的队列槽位语义仍需单独验证。 |
| `test_effects.py` | 3 | 1 | 2 | `test_migration_search.py::test_legacy_effect_token_cleanup_chinese_and_english` 覆盖符号清洗。在线卡牌详情/效果文本替换不是旧版等价流程；未获取和空勘误状态仍需测试。 |
| `test_help.py` | 1 | 0 | 1 | 暂无帮助文本专用断言；官方事件存在帮助响应，但命令和语言说明没有内容级测试。 |
| `test_image_failure.py` | 1 | 0 | 1 | 暂无图片失败专用断言；代码保留文本并记录图片错误，失败路径仍未测试。 |
| **合计** | **173** | **32** | **141** | 统计是行为类别对应数，不是旧断言逐条移植率。 |

当前新项目有 77 项 unittest；2026-11-04 全量通过，simulate 为 11/11，真实 Gemini dispatch 检查为 6/6。T1–T19 明细及逐题来源/引用核对见 [第 8 轮验收报告](ROUND-8-VERIFICATION.md)。旧 `test_onebot*.py` 的 OneBot URL、token、事件段和 OneBot 自身回复断言不迁移；官方 QQ 事件/payload 由 `test_official_events.py` 覆盖。旧 monitor、official-source-monitor 和部署/凭据测试不迁移，因为新项目不连接旧服务、不读取旧部署密钥，也不安装旧监控任务。未在旧源码目录运行测试，也未读取任何旧环境文件。

本目录不复制旧交互日志、环境文件、NapCat 配置、monitor endpoint/密钥或任何账号凭据。
