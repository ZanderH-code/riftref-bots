# RiftRef Bots

[English](#english) | [中文](#中文)

---

## English

A monorepo for the **Riftbound (符文战场)** QQ referee bots, powered by [RiftRef (riftref.org)](https://riftref.org) and [riftref-data](https://github.com/ZanderH-code/riftref-data), containing the shared core package, the official QQ bot, and the OneBot V11 bot.

### Repository Structure

- `riftref-core/` — Shared core package for both bots
  - `text_utils.py`: Card text cleaning, CN/EN rune & resource rendering, champion/legend alias matching
  - `data_loader.py`: `RIFTREF_DATA_DIR` symlink resolution and hot-reload tracking
  - `format_utils.py`: Structured 3-section ruling layout (`【结论】` / `【结算依据】` / `【参考来源】`) and sequential citation renumbering (`[1]`, `[2]`, ...)
  - `run_regression.py`: One-command live regression suite against the shared Judge bridge
- `riftref-qq-official/` — Official QQ Bot (primary rules judge engine)
  - Async `Judge` engine with local multi-source evidence pre-retrieval, 60+ Chinese LoL champion nickname aliases (`data/card-aliases.json`), zero-downtime data hot-reload, and a localhost-only shared Judge bridge (`127.0.0.1:8092/v1/judge`)
- `riftref-bot/` — OneBot V11 Bot (NoneBot2)
  - Routes rules Q&A to the shared Judge bridge by default (with automatic local fallback), and includes an in-process SQLite FTS5 search layer plus an X account monitor

### Quick Start

1. Create virtual environments under `riftref-qq-official/` and `riftref-bot/` and install their `requirements.txt`.
2. Mount `riftref-core/` into both virtual environments via `site-packages/riftref_core.pth` (or `pip install -e ./riftref-core`).
3. Configure credentials and model endpoints based on `.env.example`, `bot.env.example`, and `x-monitor.example.json` (**never commit real secrets**).
4. Point `RIFTREF_DATA_DIR` to your synced RiftRef data directory.

---

## 中文

Riftbound（符文战场）QQ 裁判机器人 Monorepo，数据与规则来源由 [RiftRef 官网（riftref.org）](https://riftref.org) 与 [riftref-data](https://github.com/ZanderH-code/riftref-data) 提供，包含共享核心模块、QQ 官方机器人和 OneBot V11 机器人。

### 目录结构

- `riftref-core/`：双端共享核心包
  - `text_utils.py`：卡牌文本清洗、中英文符文/费用渲染、英雄/传奇别名识别
  - `data_loader.py`：`RIFTREF_DATA_DIR` 软链解析与数据热重载检测
  - `format_utils.py`：回答三段式排版（`【结论】` / `【结算依据】` / `【参考来源】`）与连续引用编号重排（`[1]`、`[2]`……）
  - `run_regression.py`：一键规则回归测试脚本
- `riftref-qq-official/`：QQ 官方机器人（主裁判引擎）
  - 内置异步 `Judge` 裁判引擎、本地多源证据预检索、60+ 英雄中文外号映射（`data/card-aliases.json`）、零断线数据热重载，以及仅监听本机的共享 Judge 桥接接口（`127.0.0.1:8092/v1/judge`）
- `riftref-bot/`：OneBot V11 机器人（NoneBot2）
  - 规则问答默认通过本地共享 Judge 桥接调用统一引擎（不可达时自动回退本地），同时内置进程内检索（SQLite FTS5）与 X 账号监控模块

### 快速开始

1. 分别在 `riftref-qq-official/` 和 `riftref-bot/` 下创建虚拟环境并安装 `requirements.txt`。
2. 将 `riftref-core/` 挂载到两个虚拟环境的 `site-packages/riftref_core.pth`（或 `pip install -e ./riftref-core`）。
3. 参考各自的 `.env.example`、`bot.env.example`、`x-monitor.example.json` 配置密钥与模型地址（**切勿提交真实密钥**）。
4. 准备 RiftRef 数据目录并通过环境变量 `RIFTREF_DATA_DIR` 指向最新数据快照。
