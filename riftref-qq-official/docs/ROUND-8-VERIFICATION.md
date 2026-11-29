# 第 8 轮缺陷工单验收

验收日期：2026-11-04。真实 Gemini 请求通过完整 `Bot.dispatch` 执行；所有 QQ 消息发送均为 mock，没有主动发送 QQ 消息。

## T1–T19

| 编号 | 结果 | 修复与验收 |
|---|---|---|
| T1 | PASS | integration 测试补入 `unittest.mock.patch`，保留工具调用和最终轮断言。 |
| T2 | PASS | 群组候选 mock 与生产分组 API 对齐；选择卡乙后，续答 query 保留 `已确认卡牌：卡乙`。 |
| T3 | PASS | 回归先确认格雷福斯、再确认阿狸卡面；最终本地资料包含两张卡和原问题相关规则/FAQ，清除待选择状态。 |
| T4 | PASS | `qqbot.main` 测试 mock 模型配置加载；文件安全测试仅使用临时目录和显式 `RIFTREF_MODEL_FILE`。 |
| T5 | PASS | 解析逗号编号、相邻编号和数字范围；过滤越界引用并只列有效来源。 |
| T6 | PASS | 要求纯文本；发送前移除 Markdown 标题、粗体、斜体和代码围栏，无序列表转换为数字列表。 |
| T7 | PASS | 分类请求超时 35 秒，失败重试一次；本地规则/卡牌已有命中时跳过分类。 |
| T8 | PASS | 来源条目没有版本字段时不生成空括号。 |
| T9 | PASS | live 脚本保留完整发送分段，并输出模型调用、工具参数、引用/来源编号、缺失编号、Markdown、msg_seq、耗时、降级及 PASS/FAIL。 |
| T10 | PASS | FAQ 与勘误检索保留文章级 URL，不再把缺失 href 变成站点根地址。 |
| T11 | PASS | 卡牌名字、歧义列表、候选选择和卡面统一使用当前目录主印刷号；其他印刷号在卡面文本中列出。 |
| T12 | PASS | 同音提示包含输入词和目标名（如“金克斯可能是金克丝”）；修正重复“请”。 |
| T13 | PASS | 英文费用相邻时清洗为 `1 Energy and 1 Fury rune`。 |
| T14 | PASS | 唯一精确规则编号直接返回原文，不弹出子条目候选。 |
| T15 | PASS | `查卡 彗`、`查卡 易` 使用明确查卡上下文；普通单字查询不被当作卡名，`易的效果是什么`可进入候选/检索流程。 |
| T16 | PASS | 入站移除 QQ mention 与 `<faceType=…>`；出站移除控制字符；仅对 URL 专用拒绝重试去链版本，内容安全拒发记录错误码并发送不含摘录的短提示。 |
| T17 | PASS | simulate 覆盖 11 组命令、选择、过期、隔离、单字名、长消息与来源 URL；每组输出 PASS/FAIL。 |
| T18 | PASS | 全量单测、simulate、Gemini live 检查及 `--check` 均通过；仅重启 `riftref-qq-official`，新实例 READY。 |
| T19 | PASS | 本文件列出验收结果、完整脚本汇总和变更文件。 |

## 自动化验收输出

全量 unittest：

```text
Ran 77 tests in 77.872s
OK
```

`python scripts/simulate.py`：

```text
PASS 卡牌中文英文编号小写和部分匹配
PASS 空卡名与不存在卡名
PASS 彗和易的单字卡名上下文
PASS 群内编号选择越界及成员隔离
PASS 候选过期
PASS 同音确认后续答
PASS 规则编号唯一命中与关键词
PASS 空检索与无结果
PASS FAQ与勘误路径
PASS 英文问题与帮助
PASS 长回复分段与 URL 完整性
SUMMARY 11/11 PASS
```

`python scripts/live_model_check.py` 使用配置的真实 Gemini，mock QQ 发送。所有案例均 `PASS`；每题只有确认消息和最终回复（`msg_seq` 为 `[1, 2]`），每段不超过 1800 字节，来源 URL 完整，无 Markdown、缺失引用或降级：

| 题目 | 模型请求数 | 工具请求 | 引用编号 = 来源编号 | 缺失 | 耗时 |
|---|---:|---|---|---|---:|
| 眩晕单位能否移动 | 5 | rule `424`、`眩晕 不能移动`、`424.2`、`424.3` | `[1, 2, 6]` | 无 | 40.14 秒 |
| 暗刃怎么打出 | 5 | errata/card/card_search_page `暗刃`、rule `待命` | `[1, 2, 8]` | 无 | 31.93 秒 |
| 规则 471.2 据守得分 | 5 | rule `471`、`据守 开始阶段 计分`、`471.2`、`开始阶段 计分步骤` | `[1, 10, 12, 13, 14, 15]` | 无 | 22.12 秒 |
| 天气范围外拒答 | 1 | 无 | 无需引用 | 无 | 3.99 秒 |
| 金克丝弃牌数量问题 | 3 | rule `弃置 尽可能 手牌`、`弃置 手牌` | `[1, 4, 11, 14]` | 无 | 35.15 秒 |
| Tank/壁垒关键词 | 3 | rule `坦克`、`815` | `[1, 7, 8, 9, 10]` | 无 | 15.45 秒 |

```text
summary: 6/6 PASS
```

`python qqbot.py --check`：`QQ 检查成功`。

## 新服务状态

最终验收后仅重启 `riftref-qq-official`。`systemctl --user show` 报告 `ActiveState=active`、`SubState=running`、`NRestarts=0`，启动时间为 `2026-11-04 15:32:03 UTC`。`qqbot.py --health` 报告 `healthy=true`、`connected=true`、`ready_at=2026-11-04T15:32:07.226827+00:00`、`last_error_code=null`。

新实例日志包含：

```text
模型已配置: antigravity/gemini-3.8-flash @ 回环
```

扫描本次服务日志未发现密钥、Authorization 或 Bearer 凭据格式；服务错误行数为 0。

## 变更文件

- `qqbot.py`
- `referee.py`
- `riftsearch.py`
- `tests/test_referee_integration.py`
- `tests/test_official_events.py`
- `tests/test_qq_safety.py`
- `tests/test_migration_search.py`
- `scripts/simulate.py`
- `scripts/live_model_check.py`
- `README.md`
- `docs/MIGRATION.md`
- `docs/ROUND-8-VERIFICATION.md`
