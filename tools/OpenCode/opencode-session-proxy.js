/**
 * OpenCode Go 会话头代理（x-opencode-session）
 *
 * 背景:
 *   OpenCode Go 从 2026-09-05 起要求每个推理请求携带 x-opencode-session，
 *   用于后端路由与 prompt cache 复用。缺失时上游直接返回:
 *     400 {"type":"error","error":{"type":"MissingSessionID",
 *          "message":"Request is missing x-opencode-session ..."}}
 *   VS Code Copilot Chat（BYOK / Custom Endpoint）不会发送这个头，
 *   而它只支持「静态」requestHeaders，无法按会话变化，所以需要本地代理补头。
 *
 * 本脚本做五件事:
 *   1. 路径映射：支持两种上游套餐（两者 base URL 不同）
 *        Go（订阅）      http://127.0.0.1:3002/v1/...       -> https://opencode.ai/inference/go/openai/v1/...
 *        按量付费（余额）http://127.0.0.1:3002/payg/v1/...  -> https://opencode.ai/inference/openai/v1/...
 *   2. 会话 ID：Copilot 每轮都会重发完整历史，因此用「第一条真正的用户消息」
 *      做 SHA-256 派生稳定 ID，同一会话每一轮都得到同一个 x-opencode-session。
 *      Copilot 会在真实提问前插入 <environment_info>/<context> 之类的
 *      user 角色前导消息，这里会自动剥掉这类 XML 块，避免所有会话塌缩成一个。
 *   3. 原样透传：Authorization、流式 SSE、工具调用、错误响应都不做改写
 *      （仅在模型名带 opencode-go/ 前缀时去掉前缀）。
 *   4. 诊断日志：打印模型、会话 ID、状态码、耗时，方便确认头已生效。
 *   5. 参数兼容：按模型能力移除不支持的 temperature / top_p / top_k。
 *      例如 kimi-k3.2-flash 的 capabilities.temperature=false（只允许 1），
 *      Copilot 带其它值会触发上游 400:
 *        invalid temperature: only 1 is allowed for this model
 *
 * 使用方法:
 *   node opencode-session-proxy.js
 *   Go 套餐      VS Code 自定义模型 URL 填 http://127.0.0.1:3002/v1/chat/completions
 *   按量付费套餐 VS Code 自定义模型 URL 填 http://127.0.0.1:3002/payg/v1/chat/completions
 *
 *   注意：同一个 key 只对「它所属的那个套餐」有效。用按量付费的 key 打 Go 端点会
 *   返回 403 EntitlementError，反之亦然。
 *
 * 可选环境变量:
 *   PROXY_PORT          监听端口，默认 3002
 *   PROXY_HOST          监听地址，默认 127.0.0.1
 *   PROXY_PLAN          不带 /payg、/go 前缀时默认走哪个套餐：go（默认）| payg
 *   OPENCODE_UPSTREAM   上游地址，默认 https://opencode.ai
 *   OPENCODE_API_KEY    客户端没带 Authorization 时兜底使用的 API Key
 *   OPENCODE_SESSION    固定会话 ID（调试用，设置后所有请求共用一个会话）
 *   PROXY_VERBOSE=1     日志里额外打印会话锚点文本
 *
 * 只用按量付费时，可以这样跑（这样 /v1/... 就直接打到按量付费）:
 *   set PROXY_PLAN=payg && set OPENCODE_API_KEY=oc_sk_xxx && node opencode-session-proxy.js
 */
import http from 'node:http';
import https from 'node:https';
import crypto from 'node:crypto';

/* ------------------------------------------------------------------ */
/* 配置                                                                */
/* ------------------------------------------------------------------ */

const UPSTREAM_ORIGIN = process.env.OPENCODE_UPSTREAM || 'https://opencode.ai';

/**
 * 两种套餐的上游 base：
 *   Go（订阅）       https://opencode.ai/inference/go
 *   按量付费（余额） https://opencode.ai/inference
 */
const PLANS = {
  go: { base: '/inference/go', label: 'OpenCode Go' },
  payg: { base: '/inference', label: 'OpenCode 按量付费' },
};

function normalizePlan(value) {
  const v = String(value || '').trim().toLowerCase();
  if (v === 'go') return 'go';
  if (v === 'payg' || v === 'pay-as-you-go' || v === 'pay_as_you_go' || v === 'console') return 'payg';
  return '';
}

const DEFAULT_PLAN = normalizePlan(process.env.PROXY_PLAN) || 'go';
const PROXY_HOST = process.env.PROXY_HOST || '127.0.0.1';
const PROXY_PORT = Number(process.env.PROXY_PORT) || 3002;
const API_KEY = (process.env.OPENCODE_API_KEY || '').trim();
const FIXED_SESSION = (process.env.OPENCODE_SESSION || '').trim();
const VERBOSE = process.env.PROXY_VERBOSE === '1';

const UPSTREAM_URL = new URL(UPSTREAM_ORIGIN);
const IS_HTTPS = UPSTREAM_URL.protocol === 'https:';
const UPSTREAM_MODULE = IS_HTTPS ? https : http;
const UPSTREAM_PORT = Number(UPSTREAM_URL.port) || (IS_HTTPS ? 443 : 80);
const UPSTREAM_HOST = UPSTREAM_URL.hostname;

/** keep-alive：复用 TLS 连接，减少每轮对话的握手开销 */
const UPSTREAM_AGENT = new UPSTREAM_MODULE.Agent({
  keepAlive: true,
  keepAliveMsecs: 15_000,
  maxSockets: 32,
});

/** 上游瞬时网络错误自动重试（仅在响应尚未回写客户端时） */
const UPSTREAM_MAX_RETRIES = 2;
const TRANSIENT_ERROR_CODES = new Set([
  'ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT', 'EPIPE',
  'EAI_AGAIN', 'EHOSTUNREACH', 'ENETUNREACH', 'ECONNABORTED',
]);

/** 逐跳头：不应转发给上游 / 客户端 */
const HOP_BY_HOP = new Set([
  'connection', 'keep-alive', 'proxy-connection', 'proxy-authenticate',
  'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade',
]);

/** Copilot 在真实提问前插入的前导 user 消息前缀（仅用于日志提示） */
const BOILERPLATE_PREFIXES = [
  '<environment_info>', '<context>', '<reminder>', '<attachments>',
  '<workspace_info>', '<editor_context>', '<user_info>', '<repo_info>',
];

/* ------------------------------------------------------------------ */
/* 路径映射                                                            */
/* ------------------------------------------------------------------ */

/**
 * 把客户端路径映射成上游路径，同时决定走哪个套餐。
 * 返回 { plan, path }。
 *
 * 前缀（可选，用来显式指定套餐）:
 *   /payg/...          -> 按量付费
 *   /go/...            -> Go
 *   /inference/...     -> 按量付费（客户端直接填了完整路径）
 *   /inference/go/...  -> Go（客户端直接填了完整路径）
 *
 * 剩余部分按 API 家族映射到对应 base 下:
 *   /v1/chat/completions -> <base>/openai/v1/chat/completions
 *   /v1/responses        -> <base>/openai/v1/responses
 *   /v1/models           -> <base>/v1/models   （注意：模型列表不在 /openai 下）
 *   /anthropic/v1/...    -> <base>/anthropic/v1/...
 *   /google/...          -> <base>/google/...
 */
function mapUpstreamPath(pathname) {
  let p = pathname || '/';
  let plan = DEFAULT_PLAN;

  // 1. 剥掉可选的套餐前缀
  if (p === '/payg' || p.startsWith('/payg/')) {
    plan = 'payg';
    p = p.slice('/payg'.length) || '/';
  } else if (p === '/go' || p.startsWith('/go/')) {
    plan = 'go';
    p = p.slice('/go'.length) || '/';
  } else if (p === '/inference/go' || p.startsWith('/inference/go/')) {
    plan = 'go';
    p = p.slice('/inference/go'.length) || '/';
  } else if (p === '/inference' || p.startsWith('/inference/')) {
    plan = 'payg';
    p = p.slice('/inference'.length) || '/';
  } else if (p.startsWith('/zen/go/')) {
    // 兼容旧的 OpenCode Zen 路径
    plan = 'go';
    p = p.slice('/zen/go'.length);
  } else if (p.startsWith('/zen/')) {
    plan = 'go';
    p = p.slice('/zen'.length);
  }

  const base = PLANS[plan].base;

  // 2. 模型列表是公开接口，且不在 /openai 前缀下
  if (p === '/v1/models' || p === '/models') return { plan, path: `${base}/v1/models` };

  // 3. 显式指定 API 家族的路径
  if (p.startsWith('/openai/') || p.startsWith('/anthropic/') ||
      p.startsWith('/google/') || p.startsWith('/systemone/')) {
    return { plan, path: base + p };
  }

  // 4. 默认按 OpenAI Chat Completions / Responses 处理（Copilot 走这里）
  if (p.startsWith('/v1/')) return { plan, path: `${base}/openai${p}` };
  if (p === '/v1') return { plan, path: `${base}/openai/v1` };

  const tail = p.startsWith('/') ? p : `/${p}`;
  return { plan, path: `${base}/openai/v1${tail}` };
}

/* ------------------------------------------------------------------ */
/* 会话 ID 派生                                                        */
/* ------------------------------------------------------------------ */

/** 把 OpenAI 的 content（字符串 / 多模态数组）拍平成纯文本 */
function contentToText(content) {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  let text = '';
  for (const part of content) {
    if (typeof part === 'string') {
      text += part;
    } else if (part && typeof part === 'object') {
      if (part.type === 'text' || part.type === 'input_text' || part.type === 'output_text') {
        text += part.text || '';
      }
    }
  }
  return text;
}

/** 收集所有 user 角色文本（兼容 Chat Completions 与 Responses API） */
function collectUserTexts(body) {
  const texts = [];

  const messages = Array.isArray(body?.messages) ? body.messages : [];
  for (const message of messages) {
    if (message && message.role === 'user') texts.push(contentToText(message.content));
  }

  // Responses API: input 可以是字符串，也可以是 item 数组
  const input = body?.input;
  if (typeof input === 'string') {
    texts.push(input);
  } else if (Array.isArray(input)) {
    for (const item of input) {
      if (!item || typeof item !== 'object') continue;
      if (item.role && item.role !== 'user') continue;
      texts.push(contentToText(item.content ?? item.text));
    }
  }

  return texts;
}

/** 收集 system / developer / instructions 文本，作为最后的兜底锚点 */
function collectSystemText(body) {
  const messages = Array.isArray(body?.messages) ? body.messages : [];
  for (const message of messages) {
    if (message && (message.role === 'system' || message.role === 'developer')) {
      const text = contentToText(message.content);
      if (text.trim()) return text;
    }
  }
  if (typeof body?.instructions === 'string' && body.instructions.trim()) return body.instructions;
  return '';
}

/**
 * 去掉文本开头的 XML 风格块，例如 Copilot 的:
 *   <environment_info>...</environment_info>
 *   <context>...<editor>...</editor></context>
 * 剥完后为空说明这条 user 消息只是前导，不应当作会话锚点。
 */
function stripLeadingTagBlocks(raw) {
  let text = String(raw || '').trim();
  let previous;
  do {
    previous = text;
    text = text.replace(/^<([a-zA-Z_][\w.:-]*)\b[^>]*>[\s\S]*?<\/\1>\s*/, '');
  } while (text !== previous);
  return text.trim();
}

/** 有些客户端会把真实提问包在 <user_query>…</user_query> 里，单独兜底解包 */
const QUERY_TAGS = 'user_query|user_message|user_request|query|prompt|request|task';

function unwrapQueryTag(raw) {
  const text = String(raw || '').trim();
  const match = text.match(new RegExp(`^<(?:${QUERY_TAGS})\\b[^>]*>([\\s\\S]*)</(?:${QUERY_TAGS})>$`, 'i'));
  return match ? match[1].trim() : '';
}

/** 从一条 user 消息里提取可用于会话锚点的真实文本 */
function extractAnchor(raw) {
  const stripped = stripLeadingTagBlocks(raw);
  if (!stripped) return unwrapQueryTag(raw);
  return unwrapQueryTag(stripped) || stripped;
}

/** 归一化空白后做 SHA-256，得到确定性的会话 ID */
function makeSessionId(text) {
  const normalized = String(text).replace(/\s+/g, ' ').trim();
  return `ses_${crypto.createHash('sha256').update(normalized, 'utf8').digest('hex').slice(0, 32)}`;
}

/**
 * 派生会话 ID。
 * 返回 { id, source, anchor }，source 用于日志区分来源。
 */
function deriveSession(body) {
  if (FIXED_SESSION) return { id: FIXED_SESSION, source: 'env', anchor: '' };

  for (const raw of collectUserTexts(body)) {
    const text = extractAnchor(raw);
    if (text) return { id: makeSessionId(text), source: 'derived', anchor: text };
  }

  const systemText = collectSystemText(body);
  if (systemText) {
    return { id: makeSessionId(systemText), source: 'system', anchor: systemText };
  }

  // 没有任何可用的文本锚点：随机 ID 至少能保证请求能过路由检查
  return { id: `ses_${crypto.randomUUID().replace(/-/g, '')}`, source: 'random', anchor: '' };
}

/* ------------------------------------------------------------------ */
/* 模型能力目录（采样参数兼容）                                        */
/* ------------------------------------------------------------------ */

/**
 * 部分模型在 /v1/models 的能力元数据里标明 temperature / top_p / top_k 不受支持，
 * 例如 kimi-k3.2-flash 的 capabilities.temperature=false。
 * 这类模型只接受 provider 默认值（Kimi 系为 temperature=1），Copilot 若带上
 * 其它值，上游会返回:
 *   400 invalid_request_error: invalid temperature: only 1 is allowed for this model
 *
 * 处理方式：周期性拉取 <base>/v1/models 的 capabilities，把「模型不支持、但请求里
 * 实际带了」的采样参数删掉，让上游回落到默认值（与 OpenCode 自己的行为一致）。
 */
const MODEL_CATALOG_SUCCESS_TTL_MS = 10 * 60 * 1000;
const MODEL_CATALOG_FAILURE_RETRY_MS = 60 * 1000;
const MODEL_CATALOG_TIMEOUT_MS = 8000;

/** plan -> { at, ok, byId: Map<modelId, capabilities> } */
const catalogCache = new Map();
/** plan -> 正在进行的拉取 Promise，避免并发请求重复拉目录 */
const catalogInflight = new Map();

/** 会按模型能力决定去留的采样参数（键名与 capabilities 字段一致） */
const SAMPLING_PARAM_FIELDS = ['temperature', 'top_p', 'top_k'];
/** Gemini 请求形状里对应的字段名 */
const GEMINI_SAMPLING_FIELD = { temperature: 'temperature', top_p: 'topP', top_k: 'topK' };

/** 向上游发一个 GET 并解析 JSON（用于拉取模型目录） */
function fetchJsonFromUpstream(urlPath, authHeader) {
  return new Promise((resolve, reject) => {
    const catalogReq = UPSTREAM_MODULE.request({
      hostname: UPSTREAM_HOST,
      port: UPSTREAM_PORT,
      protocol: UPSTREAM_URL.protocol,
      method: 'GET',
      path: urlPath,
      agent: UPSTREAM_AGENT,
      headers: {
        accept: 'application/json',
        'accept-encoding': 'identity',
        'user-agent': 'opencode-session-proxy/1.0',
        ...(authHeader ? { authorization: authHeader } : {}),
      },
    }, res => {
      if ((res.statusCode || 0) < 200 || (res.statusCode || 0) >= 300) {
        res.resume();
        reject(new Error(`HTTP ${res.statusCode}`));
        return;
      }
      const chunks = [];
      res.on('data', chunk => chunks.push(chunk));
      res.on('end', () => {
        try {
          resolve(JSON.parse(Buffer.concat(chunks).toString('utf8')));
        } catch (err) {
          reject(new Error(`JSON 解析失败: ${err.message}`));
        }
      });
      res.on('error', reject);
    });
    catalogReq.setTimeout(MODEL_CATALOG_TIMEOUT_MS, () => catalogReq.destroy(new Error('请求超时')));
    catalogReq.on('error', reject);
    catalogReq.end();
  });
}

/** 拉取指定套餐的模型能力目录；失败返回 null（调用方降级到内置规则） */
async function getModelCatalog(plan, authHeader) {
  const cached = catalogCache.get(plan);
  if (cached) {
    const ttl = cached.ok ? MODEL_CATALOG_SUCCESS_TTL_MS : MODEL_CATALOG_FAILURE_RETRY_MS;
    if (Date.now() - cached.at < ttl) return cached.byId;
  }
  if (catalogInflight.has(plan)) return catalogInflight.get(plan);

  const task = (async () => {
    try {
      const data = await fetchJsonFromUpstream(`${PLANS[plan].base}/v1/models`, authHeader);
      const byId = new Map();
      for (const item of Array.isArray(data?.data) ? data.data : []) {
        if (item && typeof item.id === 'string' && item.capabilities) byId.set(item.id, item.capabilities);
      }
      if (byId.size === 0) throw new Error('模型列表为空');
      catalogCache.set(plan, { at: Date.now(), ok: true, byId });
      return byId;
    } catch (err) {
      console.warn(`[proxy] 获取模型能力列表失败 (${plan}): ${err.message}，临时使用内置兼容规则`);
      catalogCache.set(plan, { at: Date.now(), ok: false, byId: new Map() });
      return null;
    } finally {
      catalogInflight.delete(plan);
    }
  })();

  catalogInflight.set(plan, task);
  return task;
}

/** 模型目录不可用时的兜底：已知不支持采样参数的模型族 */
function fallbackCapabilities(model) {
  if (/^kimi-k3(?:[.\-]|$)/i.test(model)) return { temperature: false, top_p: false, top_k: false };
  return null;
}

/**
 * 删除请求体中当前模型不支持的采样参数。
 * 直接原地修改 body，返回被删掉的字段名列表（用于日志）。
 */
async function sanitizeUnsupportedSamplingParams(body, model, plan, authHeader) {
  if (!body || typeof body !== 'object' || Array.isArray(body) || !model) return [];

  const byId = await getModelCatalog(plan, authHeader);
  const capabilities = byId?.get(model) || fallbackCapabilities(model);
  if (!capabilities) return [];

  const removed = [];

  for (const field of SAMPLING_PARAM_FIELDS) {
    if (capabilities[field] !== false) continue;
    if (Object.prototype.hasOwnProperty.call(body, field)) {
      delete body[field];
      removed.push(field);
    }
  }

  // Gemini 形状: generationConfig.temperature / topP / topK
  const generationConfig = body.generationConfig;
  if (generationConfig && typeof generationConfig === 'object' && !Array.isArray(generationConfig)) {
    for (const field of SAMPLING_PARAM_FIELDS) {
      const key = GEMINI_SAMPLING_FIELD[field];
      if (capabilities[field] === false && Object.prototype.hasOwnProperty.call(generationConfig, key)) {
        delete generationConfig[key];
        removed.push(`generationConfig.${key}`);
      }
    }
  }

  return removed;
}

/* ------------------------------------------------------------------ */
/* 请求处理                                                            */
/* ------------------------------------------------------------------ */

function isTransientNetworkError(err) {
  if (err && TRANSIENT_ERROR_CODES.has(err.code)) return true;
  return /socket disconnected|TLS connection|connection reset|ECONNRESET/i.test(String(err?.message || ''));
}

function timestamp() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function preview(text, limit = 40) {
  const flat = String(text).replace(/\s+/g, ' ').trim();
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat;
}

function readRequestBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on('data', chunk => chunks.push(chunk));
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

/** 组装转发给上游的请求头 */
function buildUpstreamHeaders(req, bodyLength, sessionId) {
  const headers = {};

  for (const [name, value] of Object.entries(req.headers)) {
    if (HOP_BY_HOP.has(name)) continue;
    if (name === 'host' || name === 'content-length') continue;
    // 强制使用未压缩响应，便于记录错误正文；对话响应体积很小，影响可忽略
    if (name === 'accept-encoding') continue;
    // x-opencode-session 由下面统一决定
    if (name === 'x-opencode-session') continue;
    headers[name] = value;
  }

  headers.host = UPSTREAM_HOST;
  headers['accept-encoding'] = 'identity';
  if (bodyLength > 0) headers['content-length'] = String(bodyLength);
  if (!headers['user-agent']) headers['user-agent'] = 'opencode-session-proxy/1.0';

  if (sessionId) headers['x-opencode-session'] = sessionId;
  if (!headers.authorization && API_KEY) headers.authorization = `Bearer ${API_KEY}`;

  return headers;
}

function sendProxyError(res, status, message, detail) {
  if (res.headersSent) {
    if (!res.writableEnded) res.end();
    return;
  }
  const payload = { error: { type: 'proxy_error', message, detail } };
  res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8' });
  res.end(JSON.stringify(payload));
}

/** 只保留可以安全回写给客户端的响应头 */
function pickResponseHeaders(upstreamHeaders) {
  const headers = {};
  for (const [name, value] of Object.entries(upstreamHeaders)) {
    if (HOP_BY_HOP.has(name)) continue;
    headers[name] = value;
  }
  return headers;
}

async function handleProxy(req, res, url, upstream) {
  const startedAt = Date.now();
  const method = req.method || 'GET';
  const planLabel = PLANS[upstream.plan]?.label || upstream.plan;

  let bodyBuffer;
  try {
    bodyBuffer = await readRequestBody(req);
  } catch (err) {
    sendProxyError(res, 400, `读取请求体失败: ${err.message}`);
    return;
  }

  // 解析 JSON：用于取模型名、派生会话、去掉模型前缀
  let json = null;
  if (bodyBuffer.length > 0) {
    const contentType = String(req.headers['content-type'] || '');
    if (contentType.includes('json') || bodyBuffer[0] === 0x7b /* { */) {
      try {
        let text = bodyBuffer.toString('utf8');
        if (text.charCodeAt(0) === 0xfeff) text = text.slice(1); // 容忍 UTF-8 BOM
        json = JSON.parse(text);
      } catch {
        json = null; // 非 JSON 就按原样透传
      }
    }
  }

  let model = typeof json?.model === 'string' ? json.model : '';
  let bodyChanged = false;

  // 兼容 opencode-go/xxx 这种配置写法
  if (model && /^(?:opencode-go|opencode)\//i.test(model)) {
    model = model.replace(/^(?:opencode-go|opencode)\//i, '');
    json.model = model;
    bodyChanged = true;
  }

  // 按模型能力移除不支持的采样参数。
  // 典型场景：kimi-k3.2-flash 只允许 temperature=1，Copilot 传 0/0.2 等会 400。
  if (json && typeof json === 'object' && !Array.isArray(json)) {
    const removedParams = await sanitizeUnsupportedSamplingParams(
      json, model, upstream.plan, req.headers.authorization
    );
    if (removedParams.length > 0) {
      bodyChanged = true;
      console.log(`[proxy] 已移除 ${model} 不支持的参数: ${removedParams.join(', ')}`);
    }
  }

  // 客户端自带 x-opencode-session 时优先尊重（例如用 requestHeaders 静态注入）
  const clientSession = req.headers['x-opencode-session'];
  let session;
  if (typeof clientSession === 'string' && clientSession.trim()) {
    session = { id: clientSession.trim(), source: 'client', anchor: '' };
  } else if (bodyBuffer.length > 0 && json) {
    session = deriveSession(json);
  } else {
    session = { id: '', source: 'none', anchor: '' };
  }

  if (bodyChanged) bodyBuffer = Buffer.from(JSON.stringify(json), 'utf8');

  const headers = buildUpstreamHeaders(req, bodyBuffer.length, session.id);

  let attempt = 0;
  let upstreamReq = null;
  let clientClosed = false;

  // 用户在 Copilot 里点“停止”时及时中断上游，避免继续计费/占用连接
  res.on('close', () => {
    if (res.writableEnded) return;
    clientClosed = true;
    upstreamReq?.destroy();
  });
  // 客户端断开后 write 产生的 EPIPE/ECONNRESET 不应让进程崩溃
  res.on('error', () => {});

  const forward = () => {
    const options = {
      hostname: UPSTREAM_HOST,
      port: UPSTREAM_PORT,
      protocol: UPSTREAM_URL.protocol,
      method,
      path: upstream.path + url.search,
      headers,
      agent: UPSTREAM_AGENT,
    };

    upstreamReq = UPSTREAM_MODULE.request(options, upstreamRes => {
      const status = upstreamRes.statusCode || 502;
      const duration = Date.now() - startedAt;

      res.writeHead(status, pickResponseHeaders(upstreamRes.headers));
      res.flushHeaders?.();
      res.socket?.setNoDelay(true);

      // 错误响应收集一小段正文，方便直接在控制台看到原因
      let errorPreview = '';
      let bytes = 0;

      upstreamRes.on('data', chunk => {
        bytes += chunk.length;
        if (status >= 400 && errorPreview.length < 4096) {
          errorPreview += chunk.toString('utf8');
        }
        if (!clientClosed) res.write(chunk);
      });

      upstreamRes.on('end', () => {
        if (!clientClosed) res.end();
        const sessionLabel = session.id ? `${session.id.slice(0, 12)}… (${session.source})` : '-';
        console.log(
          `[${timestamp()}] ${method} ${url.pathname} -> ${status} | plan=${upstream.plan} | model=${model || '-'} | ` +
          `session=${sessionLabel} | ${duration}ms | ${(bytes / 1024).toFixed(1)}KB`
        );
        if (status >= 400) {
          console.error(`[proxy] 上游错误 ${status}: ${errorPreview.slice(0, 500)}`);
        }
        if (VERBOSE && session.anchor) {
          console.log(`[proxy] 会话锚点: ${preview(session.anchor, 80)}`);
        }
      });

      upstreamRes.on('error', err => {
        if (clientClosed) return;
        console.error(`[proxy] 上游响应中断: ${err.message}`);
        if (!res.writableEnded) res.end();
      });
    });

    upstreamReq.on('error', err => {
      if (clientClosed) return;
      if (res.headersSent) {
        console.error(`[proxy] 上游连接中断: ${err.message}`);
        if (!res.writableEnded) res.end();
        return;
      }
      if (isTransientNetworkError(err) && attempt < UPSTREAM_MAX_RETRIES) {
        attempt += 1;
        console.warn(`[proxy] 瞬时网络错误，第 ${attempt} 次重试: ${err.message}`);
        setTimeout(forward, 800 * attempt);
        return;
      }
      console.error(`[proxy] 转发失败: ${err.message}`);
      sendProxyError(res, 502, `无法连接 ${planLabel}: ${err.message}`, upstream.path);
    });

    upstreamReq.end(bodyBuffer.length > 0 ? bodyBuffer : undefined);
  };

  forward();
}

/* ------------------------------------------------------------------ */
/* HTTP 服务                                                           */
/* ------------------------------------------------------------------ */

const server = http.createServer((req, res) => {
  let url;
  try {
    url = new URL(req.url || '/', `http://${req.headers.host || 'localhost'}`);
  } catch {
    sendProxyError(res, 400, '无效的请求路径');
    return;
  }

  // 浏览器场景下的预检请求（扩展本身不需要，但方便用网页调试）
  if (req.method === 'OPTIONS') {
    res.writeHead(204, {
      'Access-Control-Allow-Origin': '*',
      'Access-Control-Allow-Headers': '*',
      'Access-Control-Allow-Methods': 'GET, POST, OPTIONS',
      'Access-Control-Max-Age': '86400',
    });
    res.end();
    return;
  }

  if (url.pathname === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify({
      ok: true,
      upstream: UPSTREAM_ORIGIN,
      port: PROXY_PORT,
      defaultPlan: DEFAULT_PLAN,
      plans: Object.fromEntries(
        Object.entries(PLANS).map(([name, p]) => [name, `${UPSTREAM_ORIGIN}${p.base}`])
      ),
      fixedSession: FIXED_SESSION || null,
      hasEnvApiKey: Boolean(API_KEY),
    }));
    return;
  }

  if (url.pathname === '/' || url.pathname === '/info') {
    res.writeHead(200, { 'Content-Type': 'application/json; charset=utf-8' });
    res.end(JSON.stringify({
      name: 'opencode-session-proxy',
      description: '为 VS Code Copilot 的 OpenCode 请求补齐 x-opencode-session（支持 Go 与按量付费）',
      upstream: UPSTREAM_ORIGIN,
      defaultPlan: DEFAULT_PLAN,
      usage: {
        go: {
          chatCompletions: `http://${PROXY_HOST}:${PROXY_PORT}/v1/chat/completions`,
          responses: `http://${PROXY_HOST}:${PROXY_PORT}/v1/responses`,
          models: `http://${PROXY_HOST}:${PROXY_PORT}/v1/models`,
        },
        payg: {
          chatCompletions: `http://${PROXY_HOST}:${PROXY_PORT}/payg/v1/chat/completions`,
          responses: `http://${PROXY_HOST}:${PROXY_PORT}/payg/v1/responses`,
          models: `http://${PROXY_HOST}:${PROXY_PORT}/payg/v1/models`,
        },
      },
    }, null, 2));
    return;
  }

  const upstream = mapUpstreamPath(url.pathname);
  handleProxy(req, res, url, upstream).catch(err => {
    console.error(`[proxy] 未捕获异常: ${err?.stack || err}`);
    sendProxyError(res, 500, `代理内部错误: ${err?.message || err}`);
  });
});

// 对话请求可能很长，关闭“接收请求”的总时长限制
server.requestTimeout = 0;
server.headersTimeout = 60_000;

server.on('clientError', (err, socket) => {
  if (socket.writable) socket.end('HTTP/1.1 400 Bad Request\r\n\r\n');
});

server.on('error', err => {
  if (err.code === 'EADDRINUSE') {
    console.error(`[proxy] 端口 ${PROXY_PORT} 已被占用：可能已经有一个代理实例在运行。`);
    console.error('[proxy] 请先关闭旧窗口（或在任务管理器结束旧的 node 进程），或设置 PROXY_PORT 换一个端口。');
  } else {
    console.error(`[proxy] 启动失败: ${err.message}`);
  }
  process.exit(1);
});

server.listen(PROXY_PORT, PROXY_HOST, () => {
  console.log('============================================================');
  console.log(' OpenCode 会话头代理 (x-opencode-session)');
  console.log('============================================================');
  console.log(` 监听地址 : http://${PROXY_HOST}:${PROXY_PORT}`);
  console.log(` 默认套餐 : ${DEFAULT_PLAN} (${PLANS[DEFAULT_PLAN].label})`);
  console.log(` Go 上游  : ${UPSTREAM_ORIGIN}${PLANS.go.base}`);
  console.log(` 按量上游 : ${UPSTREAM_ORIGIN}${PLANS.payg.base}`);
  console.log(` 健康检查 : http://${PROXY_HOST}:${PROXY_PORT}/health`);
  if (FIXED_SESSION) console.log(` 固定会话 : ${FIXED_SESSION} (OPENCODE_SESSION)`);
  if (API_KEY) console.log(' 兜底密钥 : 已从 OPENCODE_API_KEY 读取');
  console.log('');
  console.log(' VS Code Copilot 自定义模型 URL 填:');
  console.log('   Go 套餐:');
  console.log(`     http://${PROXY_HOST}:${PROXY_PORT}/v1/chat/completions`);
  console.log('   按量付费套餐:');
  console.log(`     http://${PROXY_HOST}:${PROXY_PORT}/payg/v1/chat/completions`);
  console.log('   或让 VS Code 自动发现模型，Provider URL 填:');
  console.log(`     http://${PROXY_HOST}:${PROXY_PORT}/v1        (Go)`);
  console.log(`     http://${PROXY_HOST}:${PROXY_PORT}/payg/v1   (按量付费)`);
  console.log('');
  console.log(' 注意: key 与套餐必须匹配，否则上游返回 403 EntitlementError。');
  console.log(' 保持此窗口运行，Ctrl+C 退出。');
  console.log('============================================================');
});

for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => {
    console.log(`\n[proxy] 收到 ${signal}，正在关闭...`);
    server.close(() => process.exit(0));
    setTimeout(() => process.exit(0), 3000).unref();
  });
}
