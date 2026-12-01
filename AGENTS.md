# RiftRef Bots Engineering & Ruling Regression Rules

本文件定义修改本仓库及线上双 Bot（`riftref-qq-official`、`riftref-bot`、`riftref-judge`、`riftref-core`）时必须遵守的工程与验收流程。

## 1. 准确度优先原则
- 任何性能、并发或超时优化都不得以牺牲裁定准确度为代价（例如：不得对 `group/bot` 强行降级推理档位，不得在证据裁剪时误删已确认卡面、勘误或机制核心规则）。

## 2. 裁判错判四步闭环
每次发现线上规则裁定错误，必须按以下四步处理，**禁止针对单卡硬编码特判**：
1. **根因归类**：
   - **检索漏召回 / 术语错位** → 补 `riftref-qq-official/data/glossary.json` 口语映射，或检查 `referee.py` 的父条款/邻近兄弟条款自动补全。
   - **卡名/简称消歧误判** → 补 `riftref-qq-official/data/card-aliases.json` 或修正 `card_mentions.py`。
   - **通用时序/机制漏步** → 在 `riftref-qq-official/referee.py` 的 `battle_sequence_block` 等机制提示块中补充通用规则。
2. **固化回归用例**：将原题及关键断言（`must_contain` / `must_not_contain`）追加到 `riftref-core/run_regression.py`。
3. **线上回归验收**：重启受影响服务后运行：
   ```bash
   /home/ubuntu/riftref-core/run_regression.py --case <case-id>
   ```
4. **同步仓库**：确认无敏感信息后，同步改动至 `riftref-bots` 并推送。

## 3. 配置与上线验收清单
- **systemd / `.env` 改动**：不能只看 `systemctl is-active`，必须核验 `curl -sf http://127.0.0.1:8092/v1/health` 返回的 `model_ready: true`、`model`、`effort`、`revision` 与预期一致。
- **格式 / 桥接 / 卡名改动**：重启后必须跑至少 1 条真实端到端问答探针，肉眼核对：
  - `type == "CitationAnswer"`（未降级成纯检索片段）
  - `【结论】` 首行是真正结论（未被前置提示行污染）
  - `【参考来源】` 非空且引用编号连续（不误伤正文里的年份或数值区间）
- **架构级改动**：涉及新增/拆分服务、流量入口切换或公共后处理重构时，上线前应做一次独立只读 Review。
