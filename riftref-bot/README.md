# RiftRef QQ 裁判机器人

基于 Python、NoneBot2 和 OneBot v11。此目录可单独作为 Git 仓库管理；网站仓库代码和机器人凭据不属于本项目提交内容。

## 功能

- 群内 `@机器人 查卡 卡名`：返回卡牌说明、卡图和 RiftRef 链接；有多个匹配时列出编号供用户选择。
- `@机器人 搜索 关键词或规则编号`：查看现行核心规则和赛事规则原文及来源；多个匹配时回复编号查看。
- 若自然语言问题中的卡牌简称对应多张卡，机器人会列出候选；回复编号或完整卡名后，它会接着回答原问题（两分钟内有效）。
- `@机器人 自然语言规则问题` 或 `@机器人 问 问题`：模型可用 `search_riftref` 工具分类型检索卡牌、勘误、FAQ、当前核心规则和赛事规则；具体卡牌问题优先核对卡面和勘误，再追查规则引用。无法从资料确认时明确说明依据不足。
- 模型可通过 `site_index` 检索 RiftRef 的中英文站内索引，查找页面、文章及其链接；索引随项目资料更新，结果并非实时网页浏览。
- 检索服务超时、报错或返回无效数据时，停止模型裁定并提示服务异常及依据不足；正常检索没有结果不视为服务故障。
- 模型问答先检查是否属于符文战场规则、卡牌、FAQ、勘误或 RiftRef 资料；范围检查失败时停止处理。模型服务失败时会按权限、限流、额度耗尽、服务故障、超时、连接或响应异常分类提示，不展示上游原始响应。可通过 `LLM_FALLBACK_MODELS` 按顺序配置最多三个备用模型，也可使用 Magpie 的 `model:effort` 后缀设置推理强度；主模型为推理模型时可设置 `LLM_PRIMARY_REASONING=1`，让主模型也使用更高的输出上限。备用模型仅在账号停用、权限拒绝、限流、额度耗尽、服务故障、连接失败或模型不可用时尝试；超时不会切换。备用模型会使用更高的输出上限，同一次回答首次成功后会固定使用该模型；若所有模型均提示额度耗尽，则提示联系管理员。模型因推理耗尽输出而返回空回复时，会用完整超时在同一模型上重试一次；仍为空则提示“没有生成回答”。回答阶段的单次模型调用最长等待 150 秒，以便 Magpie 在组内切换成员后完成，整个提问仍以十分钟为上限。推荐由 Magpie 分流组负责组内切换；`LLM_FALLBACK_MODELS` 留空即不启用 Bot 自身的多层备用（代码保留，可按需加回）。该检查使用模型，可能误判，也不能替代使用频率限制。
- 模型最终消息只显示简短回答及来源名称、链接，不粘贴检索到的资料全文；未被回答引用的补充资料单独列出。
- 模型任务最多同时执行两项，繁忙时提示排队；每次提问总等待时间为十分钟，超时后不会发送迟到的回答。正在运行的后台任务会占用名额直到真正结束；群内最终回答会 @提问者。
- 卡图消息超时或失败时只记录日志，不另发文本回退，避免同一查询出现两条回复。
- 本机检索接口提供 `/v1/health` 和 `/v1/search`，包含规则、FAQ、勘误、卡牌；目前知识库没有独立判例数据，`kind=case` 会返回空列表。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item bot.env.example .env
python referee.py "苍穹腾蛟打出后的结算流程"
$env:RIFTREF_DATA_DIR = "<同步后的数据目录>"
python -m unittest -v
```

仓库不含卡牌与规则数据，测试需要用 `RIFTREF_DATA_DIR` 指向一份完整数据。`test_onebot*.py` 是连接运行中机器人的手动检查脚本，不含单元测试。

NoneBot 的本地 OneBot 地址为 `ws://127.0.0.1:8080/onebot/v11/ws`。`test_search_api.py` 会启动真实本机 HTTP 服务并验证接口。

## 本地交互记录

机器人为实际处理的消息生成交互编号，异步写入 UTC 日期分割的 JSON Lines 文件，默认目录为运行时工作目录下的 `logs/interactions/`。设置 `RIFTREF_INTERACTION_LOG_DIR` 可更改目录；`RIFTREF_INTERACTION_RETENTION_DAYS` 默认 30 天，`RIFTREF_INTERACTION_MAX_BYTES` 默认 209715200 字节。写入时最多每 5 分钟清理一次过期文件，再按日期删除最旧文件以满足大小上限；没有写入时不会自动清理。目录权限为 0700，文件为 0600。

每行是 `start`、`send` 或 `finish` 事件，通过 `interaction_id` 关联。开始事件包含 UTC 时间、聊天类型、群号、用户号、入站消息编号和原文；结束事件包含实际处理文本、类型、候选选择、处理结果和耗时。发送事件包含序号、纯文本、图片 URL 或图片标记、发送状态及消息编号或异常类型。`sent` 表示适配器返回了消息编号，`failed` 表示发送调用抛错；卡图异常或缺少发送编号记为 `unconfirmed`，不能推断用户是否收到。被忽略的群消息和健康检查不记录。

使用标准库脚本检索；多个条件同时满足时输出对应交互的完整时间线，日期范围按 UTC 文件日期筛选：

```sh
python interaction_log.py --from-date 2026-11-01 --to-date 2026-11-03 --user-id 123456
python interaction_log.py --group-id 123456 --status failed --keyword 符文
python interaction_log.py --interaction-id INTERACTION_ID
python interaction_log.py --result timeout
```

这些记录包含用户问题、回复文本及 QQ 号，应限制读取、备份和分享。记录前会屏蔽 `bot.env`、`.env` 的值和当前环境中名称含密钥或凭据的值（仅替换长度至少 8 个字符的值），以及 Authorization 内容，但脱敏无法保证识别用户输入的所有未知秘密。队列满、进程异常退出或文件不可写时，记录可能丢失；这些情况不会阻止机器人回复。

## API

- `GET /v1/health`
- `GET /v1/search?q=103.2&kind=rule&limit=6`
- 可用参数：`kind`、`q`、`card_name`、`rule_number`、`limit`。例如先用 `kind=card&card_name=RAD-060/167` 查卡面，再用 `kind=rule&q=打出后的结算` 查核心规则。
- 可选 kind：`rule`（核心规则）、`tournament_rule`（赛事规则）、`faq`、`errata`、`card`、`case`、`site_index`（中英文站内索引）；limit 最大 10，查询最多 300 字符。两个规则集可能有相同编号，按类型分别查询。
- bot 设置 `RIFTREF_SEARCH_API=http://127.0.0.1:8091` 后会通过此接口统一检索。
- 始终仅绑定 `127.0.0.1`，不应设置公网监听。
- `RIFTREF_DATA_DIR` 可指向与机器人共享的 JSON 资料目录，机器人和检索接口会从中读取 `cards-catalog.json`、`cards-catalog.zh-CN.json`、`site-search.en.json`、`site-search.zh-CN.json`、`rule-editions.json`（符号链接只解析一次，整组文件来自同一修订）。读取时会校验 JSON 与基本字段；目录不存在、文件缺失或内容异常时整组回退到内置 `data/`，日志只记录原因。资料变更在重启后生效；切换资料版本时请同时重启 `riftref-bot` 和 `riftref-search-api`，确保两者使用同一修订。

## Azure 部署

将此目录代码放入 `/home/riftadmin/riftref-bot/`，保留服务器现有 `data/`、`.venv/`、`bot.env`、NapCat 配置和服务文件。`bot.env` 不要复制到 GitHub。

```sh
sudo install -m 644 riftref-search-api.service /etc/systemd/system/riftref-search-api.service
sudo systemctl daemon-reload
sudo systemctl enable --now riftref-search-api.service
curl --fail http://127.0.0.1:8091/v1/health
```

机器人服务仍使用原有 `riftref-bot.service` 和服务器本机环境配置，在 `bot.env` 增加 `RIFTREF_SEARCH_API=http://127.0.0.1:8091`。NapCat 反向 WebSocket 与大模型管理端均不需要对公网开放。

## 官方资料监测

`official-source-monitor.timer` 每天在服务器运行网站仓库中的官方来源检查。服务器上的 `~/riftref-source-monitor` 是网站主分支的独立只读副本，使用 `~/.ssh/riftref_source_monitor` 只读部署密钥更新；不会自动修改网站或机器人数据。

最新状态在 `~/riftref-source-reports/latest.json`，其中 `reportDirectory` 指向本次报告、来源健康信息、候选快照和运行日志。`changed` 表示有差异待审核，`failed` 表示检查失败，不代表没有更新。使用 `systemctl status official-source-monitor.service official-source-monitor.timer` 查看运行状态；现有 `riftref-monitor.timer` 仍负责机器人健康监控。
