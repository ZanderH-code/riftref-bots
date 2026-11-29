# RiftRef Bots

Riftbound（符文战场）QQ 裁判机器人 Monorepo，包含共享核心模块、QQ 官方机器人和 OneBot V11 机器人。

## 目录结构

- `riftref-core/`：双端共享核心包
  - `text_utils.py`：卡牌文本清洗、中英文符文/费用渲染、英雄/传奇别名识别
  - `data_loader.py`：`RIFTREF_DATA_DIR` 解析与热重载检测
  - `format_utils.py`：回答三段式排版（`【结论】` / `【结算依据】` / `【参考来源】`）与连续引用重排
  - `run_regression.py`：一键规则回归测试脚本
- `riftref-qq-official/`：QQ 官方机器人（主裁判引擎）
  - 内置 `Judge` 异步裁判引擎、本地多源证据预检索、60+ 英雄中文外号映射（`data/card-aliases.json`）、数据热重载与本地共享桥接接口（`127.0.0.1:8092/v1/judge`）
- `riftref-bot/`：OneBot V11 机器人（NoneBot2）
  - 规则问答默认通过本地共享 Judge 桥接调用统一引擎（支持自动回退），同时内置进程内检索（SQLite FTS5）与 X 账号监控模块

## 快速开始

1. 分别在 `riftref-qq-official/` 和 `riftref-bot/` 下创建虚拟环境并安装 `requirements.txt`。
2. 将 `riftref-core/` 挂载到两个虚拟环境的 `site-packages/riftref_core.pth`（或 `pip install -e ./riftref-core`）。
3. 参考各自的 `.env.example` / `bot.env.example` / `x-monitor.example.json` 配置密钥与模型地址（**切勿提交真实密钥**）。
4. 准备 RiftRef 数据目录并通过环境变量 `RIFTREF_DATA_DIR` 指向最新数据快照。
