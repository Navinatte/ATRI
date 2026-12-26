# OpenCode Go 会话头代理

解决 VS Code Copilot 使用 OpenCode Go 订阅时的这个报错：

```json
{
  "type": "error",
  "error": {
    "type": "MissingSessionID",
    "message": "Request is missing x-opencode-session and cannot be routed efficiently. Please see https://opencode.ai/v2/docs/console/go/#where-can-i-use-it"
  }
}
```

## 一、问题原因

OpenCode Go 从 2026-09-05 起要求每个推理请求携带 `x-opencode-session` 头：

- 上游用它把同一段对话固定路由到同一后端，并复用 prompt cache；
- 缺失时上游直接返回 HTTP 400 `MissingSessionID`。

VS Code Copilot Chat（BYOK / Custom Endpoint）**不会发送这个头**，官方 issue 仍在 backlog：

- [microsoft/vscode#334186](https://github.com/microsoft/vscode/issues/334186)

Copilot 只支持在模型配置里写**静态** `requestHeaders`，无法按会话动态变化，所以正确做法是在本地加一层代理，由代理按会话补头。

> 说明：OpenCode CLI / TUI 自己会发这个头，所以只有 Copilot、Copilot CLI 这类第三方客户端需要代理。

## 二、代理做了什么

1. **补 `x-opencode-session`**
   Copilot 每一轮都会重发完整对话历史，所以用「第一条真正的用户消息」做 SHA-256，得到确定性的会话 ID：

   - 同一段对话的每一轮 → 同一个 `x-opencode-session`（路由稳定、缓存可复用）
   - 不同对话 → 不同 ID
   - Copilot 在真实提问前插入的 `<environment_info>…` / `<context>…` 前导消息会被自动剥掉，避免所有会话塌缩成同一个
   - 如果客户端已经自己带了 `x-opencode-session`，则原样保留、不覆盖

2. **路径映射**

   | 客户端请求 | 转发到 |
   | --- | --- |
   | `http://127.0.0.1:3002/v1/chat/completions` | `https://opencode.ai/inference/go/openai/v1/chat/completions` |
   | `http://127.0.0.1:3002/v1/responses` | `https://opencode.ai/inference/go/openai/v1/responses` |
   | `http://127.0.0.1:3002/v1/models` | `https://opencode.ai/inference/go/v1/models` |
   | `http://127.0.0.1:3002/anthropic/v1/messages` | `https://opencode.ai/inference/go/anthropic/v1/messages` |
   | `http://127.0.0.1:3002/google/...` | `https://opencode.ai/inference/go/google/...` |

3. **原样透传**
   `Authorization`、流式 SSE、工具调用、思考内容、错误响应都不改写；只有模型名带 `opencode-go/` 前缀时会自动去掉。

4. **日志**
   每条请求打印模型、会话 ID、状态码、耗时，方便确认头已生效。

5. **采样参数兼容**
   按 `/v1/models` 返回的模型能力（`capabilities.temperature` / `top_p` / `top_k`）自动移除模型不支持的采样参数。
   例如 `kimi-k3.2-flash` 的 `capabilities.temperature` 为 `false`（只允许默认值 1），Copilot 若传
   `temperature: 0.2` 会触发上游：

   ```text
   400 invalid_request_error: invalid temperature: only 1 is allowed for this model
   ```

   代理删掉该字段后由上游使用默认值，日志会提示：

   ```text
   [proxy] 已移除 kimi-k3.2-flash 不支持的参数: temperature, top_p
   ```

   模型能力列表缓存 10 分钟；拉取失败时用内置规则（`kimi-k3*` 系列）兜底。支持的模型（如 `deepseek-v4.1-flash`）参数原样透传。

## 三、快速开始

1. 确认已安装 Node.js 18+（推荐 22+）：

   ```powershell
   node --version
   ```

2. 双击 `启动OpenCode代理.cmd`，或在当前目录执行：

   ```powershell
   node opencode-session-proxy.js
   ```

   看到 `监听地址 : http://127.0.0.1:3002` 即启动成功。**使用期间保持这个窗口开着。**

3. 在 VS Code 里配置自定义模型（二选一）。

### 方式 A：自动发现模型（推荐）

`Chat: Manage Language Models` → `Add Models` → 选择 **Custom Endpoint / OpenAI Compatible**，
Base URL 填：

```text
http://127.0.0.1:3002/v1
```

API Key 填你的 OpenCode Go Key（`oc_sk_...`）。

> VS Code 会请求 `http://127.0.0.1:3002/v1/models`，代理会转成 OpenCode 的公开模型列表，因此能直接看到所有 Go 模型。

### 方式 B：手动写配置

参考 `vscode-chatLanguageModels.example.json`，把内容合并进 `chatLanguageModels.json`，
其中 `url` 必须填完整端点：

```json
"url": "http://127.0.0.1:3002/v1/chat/completions"
```

需要 Responses API 的模型（如 GPT 系列）则填：

```json
"url": "http://127.0.0.1:3002/v1/responses",
"apiType": "responses"
```

配置完成后执行 `Developer: Reload Window`，然后就能在模型选择器里看到这些模型。

## 四、验证

代理窗口里看到类似日志就说明补头成功：

```text
[14:22:01] POST /v1/chat/completions -> 200 | model=kimi-k3 | session=ses_9f3c1a2b7d4e… (derived) | 2310ms | 12.4KB
```

也可以直接用 curl 验证（把 `oc_sk_...` 换成你的 Key）：

```powershell
curl.exe -N http://127.0.0.1:3002/v1/chat/completions `
  -H "Authorization: Bearer oc_sk_..." `
  -H "Content-Type: application/json" `
  -d "{\"model\":\"kimi-k3\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}]}"
```

健康检查：

```powershell
curl.exe http://127.0.0.1:3002/health
```

## 五、可选环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PROXY_PORT` | `3002` | 监听端口 |
| `PROXY_HOST` | `127.0.0.1` | 监听地址 |
| `OPENCODE_UPSTREAM` | `https://opencode.ai` | 上游地址（一般不用改） |
| `OPENCODE_API_KEY` | 空 | 客户端没带 `Authorization` 时兜底使用的 Key |
| `OPENCODE_SESSION` | 空 | 固定会话 ID（调试用；设置后所有请求共用一个会话） |
| `PROXY_VERBOSE` | 空 | 设为 `1` 时额外打印会话锚点文本 |

示例：

```powershell
$env:PROXY_PORT = "3003"
$env:OPENCODE_API_KEY = "oc_sk_..."
node opencode-session-proxy.js
```

## 六、常见问题

**Q: 还是报 `MissingSessionID`？**

确认请求真的走了代理：看代理窗口有没有日志。如果 VS Code 里 Base URL 填的是 `https://opencode.ai/...` 直连地址，就不会经过代理。

**Q: 报 401 `OpenCode Go requires an API key`？**

API Key 没填或填错。Key 在 [OpenCode Console](https://opencode.ai/console) → Account → Personal API keys 里创建（`oc_sk_...`）。

**Q: 报 403 `OpenCode Go subscription required`？**

这个 Key 所属的 workspace 没有有效的 Go 订阅，或者该模型被隐私/地区设置限制（例如 DeepSeek 系列需要在 Settings › Privacy 里把 Regions 设为 **Global**）。

**Q: 报 `invalid temperature: only 1 is allowed for this model`？**

出现在 `kimi-k3.2-flash` 等 Kimi 推理模型（`kimi-k3` 系）。这类模型只接受默认 temperature（1），Copilot 却会带上自己的值。
当前版本的代理会按模型能力自动移除 `temperature` / `top_p` / `top_k`，确认代理日志里有 `已移除 kimi-k3.2-flash 不支持的参数: temperature` 即可。
如果日志里没有这行，说明请求没走代理或还在用旧版本脚本。

**Q: 端口 3002 被占用？**

用 `PROXY_PORT` 换一个端口，并同步修改 VS Code 里的 URL。

**Q: 多个对话共用一个会话 ID 有问题吗？**

本代理按对话内容派生 ID，正常情况下不会共用。只有「两个对话的第一条提问一字不差」时才会落到同一个 ID，这只会影响缓存/额度归因，不影响功能。

**Q: 会不会上传我的 Key？**

代理只在本机 `127.0.0.1` 监听，Key 只在内存中透传给 `opencode.ai`，不写任何文件、不打日志。

## 七、备选方案（零代码）

如果你能接受「所有对话共用一个会话 ID」，可以直接在模型的 `requestHeaders` 里写静态头：

```json
"requestHeaders": { "x-opencode-session": "ses_my_static_session" }
```

优点是简单；缺点是不同的对话会挤在同一个会话里，prompt cache 的隔离效果变差。本代理的作用就是把这个 ID 变成「按对话自动变化」。

## 八、文件说明

| 文件 | 说明 |
| --- | --- |
| `opencode-session-proxy.js` | 代理主程序（Node.js，无第三方依赖） |
| `package.json` | 声明 ESM 模块类型与启动脚本 |
| `启动OpenCode代理.cmd` | Windows 启动脚本 |
| `vscode-chatLanguageModels.example.json` | VS Code 自定义模型配置示例 |
| `README.md` | 本文档 |
