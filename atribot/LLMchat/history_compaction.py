"""Compact persistent chat history in complete turns, outside the current request."""

import json
from dataclasses import dataclass

from atribot.common_utils.message_utils import count_estimate_tokens, estimate_tokens
from atribot.core.type.context_types import Context


@dataclass(frozen=True)
class Plan:
    cut: int
    tokens: int
    turns: int
    summary_budget: int


def history_tokens(messages: list[dict]) -> int:
    """Local estimate, independent of live group context and completion usage."""
    total = count_estimate_tokens(messages)
    for msg in messages:
        for key in ("reasoning_content", "reasoning_details", "extra_content"):
            if msg.get(key):
                total += estimate_tokens(str(msg[key]))
    return total


def plan_cut(messages: list[dict], max_turns: int, high: int) -> Plan | None:
    """Keep a suffix from a user boundary. Never detach tool results or drop the newest turn."""
    if high <= 0 or not messages:
        return None
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(starts) < 2:
        return None
    total = history_tokens(messages)
    if total <= high and (max_turns <= 0 or len(starts) <= max_turns):
        return None
    low = high * 3 // 5
    reserve = min(1200, max(1, low // 5))
    budget = low - reserve - 5
    turn_target = max(1, max_turns * 3 // 5) if max_turns > 0 else len(starts)
    cut = len(messages)
    for count, start in enumerate(reversed(starts)):
        if count >= turn_target:
            break
        cost = history_tokens(messages[start:cut])
        if count and cost > budget:
            break
        cut = start
        budget -= cost
    # Do not spend an API call rewriting just a leading summary.
    if cut <= starts[0]:
        return None
    return Plan(cut, total, len(starts), reserve)


def _summarizable(messages):
    """Omit binary media and private reasoning from the summarizer input."""
    records = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            content = "\n".join(
                p.get("text", "") if p.get("type") == "text" else "[媒体]"
                for p in content if isinstance(p, dict)
            )
        record = {"role": msg["role"], "content": content}
        if msg.get("tool_calls"):
            record["functions"] = [c.get("function", {}) for c in msg["tool_calls"]]
        if msg.get("name"):
            record["name"] = msg["name"]
        records.append(record)
    return json.dumps(records, ensure_ascii=False, separators=(",", ":"))


def _bounded(text: str, budget: int) -> str:
    text = text.strip()[:2000]
    if estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


async def compact_history(ctx: Context, high: int, summarize, log, step: str) -> bool:
    """Publish the summary and the retained suffix together. Ordinary appends can proceed."""
    if ctx.async_lock.locked():
        log.info(
            "cache_history step=%s state=busy", step,
            extra={"console_brief": ("info", "[历史] 跳过压缩", "已有压缩任务在运行")},
        )
        return False
    async with ctx.async_lock:
        before = list(ctx.messages)
        role = ctx.play_role
        plan = plan_cut(before, ctx.user_max_record, high)
        if not plan:
            return False
        try:
            text = await summarize(_summarizable(before[:plan.cut]))
            text = _bounded(text, plan.summary_budget) if isinstance(text, str) else ""
        except Exception as exc:
            log.warning(
                "cache_history step=%s state=error type=%s", step, type(exc).__name__,
                extra={"console_brief": ("warning", "[历史] 压缩失败", f"{type(exc).__name__} | 保留原文")},
            )
            return False
        if not text:
            log.warning(
                "cache_history step=%s state=empty", step,
                extra={"console_brief": ("warning", "[历史] 压缩失败", "摘要为空 | 保留原文")},
            )
            return False
        # A clear, restore or role switch while awaiting the API must win.
        if (ctx.play_role != role or len(ctx.messages) < len(before)
                or any(m is not ctx.messages[i] for i, m in enumerate(before))):
            log.info(
                "cache_history step=%s state=stale", step,
                extra={"console_brief": ("info", "[历史] 跳过压缩", "上下文已变化，丢弃旧摘要")},
            )
            return False
        ctx.messages[:plan.cut] = [{"role": "assistant", "content": text}]
        after = history_tokens(ctx.messages)
        log.info(
            "cache_history step=%s state=commit turns=%s removed_messages=%s before_est=%s after_est=%s",
            step, plan.turns, plan.cut, plan.tokens, after,
            extra={"console_brief": (
                "info", "[历史] 压缩完成", f"约 {plan.tokens:,} → {after:,} tokens | 已归纳 {plan.cut} 条消息",
            )},
        )
        return True
