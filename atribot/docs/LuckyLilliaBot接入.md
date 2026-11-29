# LuckyLilliaBot(LLBot) 接入说明

本项目内置 `luckylillia` 适配器，用于对接 [LuckyLilliaBot](https://luckylillia.com/guide/introduction)（LLBot）的 **OneBot 11** 协议。
适配器复用 `onebot` 适配器的消息解析与发送链路，只覆写了与 LLBot 实现不一致的部分。

## 1. 在 LLBot 中启用 OneBot 11

在「Bot 配置 → OneBot 11」中：

| 配置项 | 建议值 | 说明 |
| --- | --- | --- |
| 启用 OneBot 11 | ✅ | |
| 连接方式 | **WebSocket 服务端(正向)** | LLBot 作为服务端，本项目主动连接 |
| 监听地址 | 本地 | |
| 端口 | 8094（与下方 `url` 一致即可） | |
| Token | 留空或自定义 | 若填写，需与 `config.json` 的 `access_token` 一致 |
| 消息格式 | **array** | 设为 `string` 时适配器会尝试自动解析 CQ 码，但建议保持 `array` |

## 2. 修改 `assets/config.json`

```json
"platforms": {
    "luckylillia": {
        "adapter": "luckylillia",
        "connection_type": "WebSocket_client",
        "access_token": "",
        "url": "127.0.0.1:8094",
        "enabled": true,
        "source_name": ""
    }
}
```

- `adapter` 必须为 `luckylillia`。
- `connection_type` 支持 `WebSocket_client`（推荐）/ `WebSocket_server` / `http`。
- `url` 只写 `host:port`，也可写完整的 `ws://host:port`。
- NapCat 与 LLBot 通常占用同一端口，同时启用会互相抢占，请把原 `napcat` 条目设为 `"enabled": false`。

## 3. 与 NapCat 适配器的差异

| 项目 | NapCat (`onebot`) | LLBot (`luckylillia`) |
| --- | --- | --- |
| 正向 WS 路径 | `/websocket` | **`/`**（LLBot 仅在该路径同时挂载 action 与事件） |
| 鉴权 | `?access_token=` | `?access_token=`（也支持 `Authorization: Bearer`） |
| 语音/文件发送 | 走额外 HTTP 端口（`file_http_url`） | **直接走 WS**，无需 HTTP 端口 |
| 本地文件地址 | `file://路径` | 绝对路径（`uri2local` 优先按本地路径处理，避免 `%`、`#` 等字符被 URL 解析） |
| 语音详情 API | `get_recordg` | `get_record` |
| 图片详情 API | `get_image`（支持 `file_id`） | `get_image`（只接受 `file`，默认会下载到本机，适配器已传 `download: false`） |
| JSON 卡片 | `data` 直接放对象 | `data.data` 需要 JSON **字符串**（适配器已自动转换） |
| 合并转发（接收） | `forward` 段自带完整 `content` | 只有 `resId`，需调用 `get_forward_msg`（**适配器已自动补全**） |

LLBot 的正向 WS `maxPayload` 为 0（无大小限制），因此语音、视频、文件都可以直接通过 WS 发送，不需要像 NapCat 那样额外开启 HTTP 服务。

## 4. 合并转发消息

NapCat 上报的 `forward` 消息段自带完整 `content`，而 LLBot 只上报 `resId`：

```json
// NapCat
{"type": "forward", "data": {"id": "...", "content": [{...}, {...}]}}
// LLBot
{"type": "forward", "data": {"id": "jFx8cvMnxmVi/j00Tag65IAhrcwFvDHJGKqRnk4xFI0rYEZTKFfkyETgNtSo750p"}}
```

若不处理，LLM 只能看到 `[CQ:forward,id=...]`，表现为“打不开转发消息”。

补全逻辑已下沉到 `onebot` 层（[forward.py](../core/platform/onebot/forward.py)），两类适配器共用：

- 已有 `content`（NapCat）：只做本地字段规范化，**不发任何请求**，行为与之前一致；
- 只有 `id`（LLBot）：调用 `get_forward_msg` 拉取并规范化（超时 8 秒，失败降级为只显示 id）；
- 引用的消息（`get_msg`）如果是合并转发同样会补全。

节点字段不完整时，`ForwardSegment` 会降级为纯文本而不是让整条消息格式化失败。

> 实现说明：WS 接收循环同时负责读取事件和 action 的 `echo` 回包。若在接收循环里
> 直接 `await` 监听器，而监听器又调用 `get_forward_msg` 等待 `echo`，两者会互相
> 等待直到超时（日志表现为 `拉取合并转发超时(8.0s)`）。因此事件统一通过内部队列
> 交给独立的分发任务执行，接收循环只负责读包，顺序保持不变。

转发的完整内容受 `TEXT_LENGTH_LIMIT`（5000 字符）限制，与原有行为一致。

## 5. 常见问题

- **连上了但收不到任何消息**：确认连接方式为「WebSocket 服务端(正向)」，且端口与 `url` 一致；本项目固定连接根路径 `/`。
- **日志出现 `LLBot 返回错误: retcode=1403`** 或 **`code=1008`**：`access_token` 与 LLBot 的 Token 不一致，修改后适配器会自动重连（指数退避，最长 30 秒一次）。
- **反向 WS 模式**：`connection_type` 设为 `WebSocket_server` 后，请在 LLBot 的「WebSocket 客户端(反向)」中填写 `ws://<本机IP>:<port>`，Token 保持一致。
- **HTTP 模式**：`connection_type` 设为 `http` 时，需要启用 LLBot 的「HTTP POST(Webhook)」并把地址指向本项目监听的地址，否则收不到事件。
