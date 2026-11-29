# 本地通知 API

本服务把 RiftRef 网站资料同步结果或本机提交的短消息，通过 QQ 官方机器人主动私聊提醒发送给唯一绑定的用户。通知服务是独立进程，只监听 `127.0.0.1`；QQ 机器人主进程不依赖它，通知配置损坏或发送失败不会阻止正常问答。

## 安全边界

- 收件人只能是用户本人：`RIFTREF_NOTIFY_OPENID` 由一次性命令 `/通知绑定 <绑定码>` 从 QQ 事件里的发送者 OpenID 写入，不接受 API 调用方指定收件人。
- 通知令牌和 OpenID 只存在于 `~/.config/riftref-qq-official/notify.env`（可用 `RIFTREF_NOTIFY_CONFIG` 改路径）。文件必须属于当前用户、不是符号链接、权限不宽于 `0600`、不超过 64 KiB。
- 服务端、脚本和异常消息不打印令牌、OpenID、绑定码或通知正文。绑定命令在交互记录中也只写 `[通知绑定命令]`，不写绑定码。
- HTTP 监听地址固定为 `127.0.0.1`，不能通过配置改成公网地址。令牌使用常量时间比较。
- 队列和状态目录为 `${XDG_STATE_HOME:-~/.local/state}/riftref-qq-official/`，目录 `0700`、文件 `0600`。

## 配置

配置文件只允许以下字段：

```text
RIFTREF_NOTIFY_TOKEN=<至少 32 字符，必需>
RIFTREF_NOTIFY_OPENID=<绑定后由机器人写入>
RIFTREF_NOTIFY_BIND_CODE=<至少 20 字符，绑定后删除>
RIFTREF_NOTIFY_PORT=8765
RIFTREF_NOTIFY_ENABLED=0
```

`RIFTREF_NOTIFY_TOKEN` 是本地 API 的 Bearer 令牌，不是 QQ access token。`RIFTREF_NOTIFY_ENABLED` 默认 `0`；未启用时 `/notify` 返回 503，但健康检查仍可用。测试可用 `RIFTREF_NOTIFY_CONFIG`、`RIFTREF_NOTIFY_STATE_DIR`、`RIFTREF_DATA_ROOT` 指向临时目录。

### 初始化与绑定

```sh
.venv/bin/python scripts/notify_setup.py init
```

脚本生成令牌和至少 20 字符的绑定码，只写入 0600 配置文件，终端不显示它们的值。用编辑器打开该文件查看绑定码，然后由本人私聊机器人发送：

```text
/通知绑定 <绑定码>
```

绑定成功后机器人把事件中的发送者 OpenID 写入配置并删除绑定码；其他 QQ 用户无法触发向本人 OpenID 的补发，也无法收到队列内容。`/通知` 可在私聊中被动补发最多 3 条排队通知；发送后若仍有剩余，会再回复 `还有 N 条待补发，再次发送 /通知 继续。`。普通私聊消息会先被动补发 1 条，再正常回答；以 `查卡`、`搜索`、`帮助` 或 `/` 开头的命令不预补发，避免占满单聊 4 条被动回复额度；普通问题仅占用其中 1 条。

其他命令：

```sh
.venv/bin/python scripts/notify_setup.py status      # 只显示路径、布尔值和端口
.venv/bin/python scripts/notify_setup.py reset-bind  # 解除绑定并生成新绑定码，保留令牌
```

启用服务前把 `RIFTREF_NOTIFY_ENABLED` 改为 `1`，然后启动 `notify_hub.py`。配置在每次提交时重新读取，因此绑定后无需重启 hub；端口和令牌改动需要重启。

```sh
.venv/bin/python notify_hub.py --check   # 只检查配置和队列，不监听端口
.venv/bin/python notify_hub.py           # 前台运行
```

用户服务示例在 `deploy/riftref-qq-notify.service`，只作为模板；仓库不会自动安装、启用或启动。

## HTTP 合约

### `GET /healthz`

无需鉴权，仅供本机检查。返回示例：

```json
{
  "ok": true,
  "configured": true,
  "enabled": true,
  "bound": true,
  "queue": 2,
  "rate": {"minute": 1, "day": 3, "minute_limit": 20, "day_limit": 1000},
  "watch_revision": "2026-11-09-abc",
  "watch_error": null
}
```

不包含令牌、OpenID、通知正文或数据目录绝对路径。

### `POST /notify`

请求头：

```text
Authorization: Bearer <RIFTREF_NOTIFY_TOKEN>
Content-Type: application/json
```

请求体：

```json
{
  "title": "可选标题，最多 120 字节",
  "body": "必填正文，最多 1400 字节",
  "url": "可选 https 链接，最多 500 字符",
  "key": "可选幂等键，最多 200 字节"
}
```

`body` 必填；控制字符会被删除；超长内容按 UTF-8 字符边界截断。`url` 必须是无用户名/密码的 `https` 地址。未提供 `key` 时按标题、正文和链接生成内容哈希；相同 `key` 或相同内容在 7 天内不会重复发送。

响应：

| 状态 | 含义 |
| --- | --- |
| `202` | 已接受。`{"status":"sent"}` 表示已主动发送；`{"status":"queued"}` 表示已排队等待限频窗口、用户开启私信或下一次互动 |
| `400` | JSON、字段或 URL 无效 |
| `401` | 缺失或错误 Bearer 令牌 |
| `409` | 重复：已发送或已在队列中 |
| `429` | 本地或平台限频；消息已排队，`reason` 为 `rate_minute`、`rate_day`、`rate_recipient` 或 `rate_global` |
| `503` | 未配置、未启用、未绑定、队列已满或 QQ 鉴权不可用；消息可能仍在队列中 |

示例：

```sh
curl -sS http://127.0.0.1:8765/notify \
  -H 'Authorization: Bearer <token>' \
  -H 'Content-Type: application/json' \
  -d '{"title":"资料更新","body":"网站规则索引已更新","url":"https://riftref.org/","key":"manual-1"}'
```

服务不提供“任意 openid”“批量发送”或“查询队列正文”的接口。

## 平台限制与失败处理

QQ 官方文档当前写明：主动私聊消息没有 `msg_id`/`event_id`；主动 C2C 对单个好友约 20 条/分钟、1000 条/天，机器人整体还受 QPS/QPM 限制；用户可以在隐私设置中关闭“允许主动发送”。被动回复的 C2C `msg_id` 有效期约 60 分钟、同一 `msg_id` 最多 4 条；群聊约 5 分钟、最多 5 条。具体额度以平台后台和实际错误码为准。

本地主动发送实现保守限频：滚动 60 秒最多 20 条、UTC 自然日最多 1000 条；平台错误码映射如下：

| 错误码 | 处理 |
| --- | --- |
| `304031` | 用户关闭私信；保留队列，等待下一次互动被动补发 |
| `304049` / `40034100` | 单好友主动限频；保留队列，返回 429 |
| `304050` | 主动消息总限频；保留队列，返回 429 |
| `40054005` | 平台判定重复；记录去重并确认队列，返回 409 |
| 401/403 | QQ 鉴权失败；保留队列，返回 503 |
| 5xx、连接失败、超时 | 保留队列，返回 202 queued |

队列最多 100 条，满时新请求返回 503，不丢弃旧通知。后台每 30 秒尝试发送一条；任何非重复的主动发送失败后，后台主动发送退避 15 分钟，期间不再请求平台，但 HTTP 接口仍可正常入队并按现有 202/429 逻辑返回。被限频或发送失败的消息保留，用户私聊机器人时优先被动补发。主动发送不携带 `msg_id`、`event_id` 或 `msg_seq`；被动补发使用平台当前事件的 `msg_id`。

## 网站资料监听

`notify_hub.py` 每 60 秒读取 `RIFTREF_DATA_ROOT`（默认 `/home/ubuntu/riftref-data`）下的 `state.json`、`current` 软链接和 `manifest.json`。第一次运行只建立基线，不补发旧版本；`revision` 变化时生成一条网站更新通知。若新 revision 在过去 10 个已见 revision 中，文案改为“资料已回退”。自动更新在尚未绑定时会先入队，绑定后可通过 `/通知` 补发。状态损坏、`current` 指向数据根目录之外或文件缺失只记录固定错误类别并继续重试，不影响机器人主进程。

`notify-watch.json` 保存最近 revision、历史、最后检查/通知时间和固定错误类别；不保存 OpenID、令牌或页面内容。

## 未验证项

本轮只在临时目录和本地 mock 中验证配置、队列、HTTP、发送器、监听和 SIGTERM，没有创建真实通知配置、没有发送真实 QQ 主动私聊。真实主动消息权限、用户关闭私信时的错误码、实际额度和平台审核结果必须在用户完成一次真实绑定后确认。
