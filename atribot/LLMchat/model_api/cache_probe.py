"""Per-HTTP-attempt measurements for chat. Never log message bodies or headers."""

import json
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from hashlib import blake2b


@dataclass(slots=True)
class CacheStep:
    uid: str
    scene: str
    provider: str
    history_est: int | None = None
    seq: int = 0


_current = ContextVar("chat_cache_call", default=None)
_key = secrets.token_bytes(32)
_previous = OrderedDict()
_MAX_SESSIONS = 256


def _tag(value):
    # Keep order, including object member order. Fingerprints expire on restart.
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    return blake2b(raw, key=_key, digest_size=12).hexdigest()


@contextmanager
def trace_call(request, increments, retry):
    step = getattr(request, "cache_step", None)
    if step is None:
        yield
        return
    token = _current.set((step, {
        "step": step.uid, "scene": step.scene,
        "provider": request.supplier_name or step.provider,
        "fallback": bool(request.supplier_name and request.model_api is None),
        "tool_round": sum(1 for m in increments if m.get("role") == "assistant" and m.get("tool_calls")),
        "json_retry": max(0, len(request.increment_messages or []) - 1),
        "model_retry": retry, "base_n": len(request.messages or []),
        "history_est": step.history_est,
    }))
    try:
        yield
    finally:
        _current.reset(token)


def _prefix(row, payload, headers):
    session = next((v for k, v in (headers or {}).items() if k.lower() == "x-opencode-session"), None)
    row["session"] = _tag(session) if session else None
    row["model"] = payload.get("model")
    row["tools"] = _tag(payload.get("tools"))
    row["params"] = _tag({k: v for k, v in payload.items() if k not in ("messages", "tools")})
    messages = payload.get("messages") or []
    row["system"] = _tag(messages[0]) if messages and messages[0].get("role") == "system" else None
    tags = tuple(map(_tag, messages))
    row["n"] = len(tags)
    if not session:
        return
    key = (row["session"], row["provider"], row["model"])
    if last := _previous.pop(key, None):
        prev_id, prev_seq, prev_base, prev_tags = last
        common = 0
        for a, b in zip(prev_tags, tags):
            if a != b:
                break
            common += 1
        row.update(prev_step=prev_id, prev_seq=prev_seq, prev_base_n=prev_base, common_n=common)
    _previous[key] = (row["step"], row["seq"], row["base_n"], tags)
    if len(_previous) > _MAX_SESSIONS:
        _previous.popitem(last=False)


def merge_usage(dst, usage):
    """Merge partial SSE metadata, never sum cumulative counters."""
    if not isinstance(usage, dict):
        return
    for name, value in usage.items():
        if isinstance(value, dict):
            if not isinstance(dst.get(name), dict):
                dst[name] = {}
            merge_usage(dst[name], value)
        elif value is not None:
            dst[name] = value


def _counts(usage):
    details = usage.get("prompt_tokens_details")
    oc = usage.get("opencode")
    tokens = oc.get("tokens") if isinstance(oc, dict) else None
    tokens = tokens if isinstance(tokens, dict) else {}
    details = details if isinstance(details, dict) else {}
    cached = details.get("cached_tokens")
    if cached is None:
        cached = usage.get("prompt_cache_hit_tokens")
    counts = {
        "prompt": usage.get("prompt_tokens"), "cached": cached,
        "completion": usage.get("completion_tokens"), "cost_usd": usage.get("cost"),
        "input": tokens.get("input"), "read": tokens.get("cache_read"),
        "write5m": tokens.get("cache_write_5m"), "write1h": tokens.get("cache_write_1h"),
    }
    return {k: v if type(v) in (int, float) else None for k, v in counts.items()}


def cache_counts(row):
    """返回 (命中, 总输入, 来源)。标准用量缺失时才使用完整的 OpenCode 计费拆分。"""
    prompt, cached = row.get("prompt"), row.get("cached")
    if type(prompt) is int and prompt > 0 and type(cached) is int and 0 <= cached <= prompt:
        return cached, prompt, "usage"
    billed = [row.get(k) for k in ("input", "read", "write5m", "write1h")]
    if all(type(v) is int and v >= 0 for v in billed) and sum(billed) > 0:
        return billed[1], sum(billed), "billing"
    return None, prompt if type(prompt) is int and prompt > 0 else None, None


def usage_cache_counts(usage):
    """从响应 usage/metadata 返回 (命中, 总输入, 来源)。"""
    if not isinstance(usage, dict):
        return None, None, None
    return cache_counts(_counts(usage))


def cache_brief(row):
    """终端只展示可读信息。会话指纹、错误详情和原始计数留在文件中。"""
    cached, total, source = cache_counts(row)
    parts = []
    if cached is not None:
        tone = "success" if cached else "warning"
        rate = f"{cached / total:.2%}"
        if cached and rate == "0.00%":
            rate = "<0.01%"
        title = f"{'命中' if cached else '未命中'} {rate}"
        parts.append(f"{cached:,}/{total:,}" + ("（计费）" if source == "billing" else ""))
    else:
        tone, title = "info", "未上报"
        if total is not None:
            parts.append(f"输入 {total:,}")
    if row.get("error"):
        tone = "error"
        title = "请求失败" + (f" · {title}" if cached is not None else "")

    scene = {"group": "群聊", "private": "私聊", "scheduled": "定时"}.get(row.get("scene"), "聊天")
    tool = row.get("tool_round")
    phase = [scene, f"工具第{tool}轮" if tool else "首轮"]
    if row.get("fallback"):
        phase.append("备用")
    for key, label in (("json_retry", "JSON重试"), ("model_retry", "模型重试"), ("http_retry", "HTTP重试")):
        if attempt := row.get(key):
            phase.append(f"{label}{attempt}")
    parts.append("·".join(phase))
    if (cost := row.get("cost_usd")) is not None:
        parts.append("$" + f"{cost:.8f}".rstrip("0").rstrip("."))
    if (ms := row.get("ms")) is not None:
        parts.append(f"{ms / 1000:.2f}s")
    return tone, f"[缓存] {title}", " | ".join(parts)


@asynccontextmanager
async def observe_post(log, payload, headers, retry):
    """Called after sanitize_payload and after selecting headers, once per POST."""
    state = _current.get()
    if state is None:
        yield None
        return
    step, fields = state
    step.seq += 1
    row = dict(fields, seq=step.seq, http_retry=retry, started_ms=time.time_ns() // 1_000_000)
    start = time.monotonic()
    try:
        _prefix(row, payload, headers)
    except Exception:
        row["prefix_error"] = True
    usage = {}

    def observe(chunk):
        if isinstance(chunk, dict):
            merge_usage(usage, chunk.get("usage"))
            if chunk.get("error") or chunk.get("type") == "error":
                row["error"] = "stream"

    try:
        yield observe
    except BaseException as exc:
        row.setdefault("error", type(exc).__name__)
        raise
    finally:
        try:
            row.update(_counts(usage))
            row["ms"] = round(1000 * (time.monotonic() - start))
            log.info(
                "cache_http %s", json.dumps(row, separators=(",", ":")),
                extra={"console_brief": cache_brief(row)},
            )
        except Exception:
            log.warning("cache_http measurement unavailable")
