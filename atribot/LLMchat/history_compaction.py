"""历史依次为旧摘要、窗口外原文、最近 N 轮。只合并前两段，不改写近期对话。"""

import json
from dataclasses import dataclass

from atribot.common_utils.message_utils import count_estimate_tokens, estimate_tokens
from atribot.core.type.context_types import Context


@dataclass(frozen=True)
class HistoryWindow:
    cut: int
    kept_turns: int
    overflow_turns: int
    summary_tokens: int
    overflow_tokens: int

    @property
    def pending_tokens(self) -> int:
        return self.summary_tokens + self.overflow_tokens


def history_threshold(ai_chat: dict) -> int:
    """没有启用分段压缩时沿用原有的历史管理方式。"""
    high = ai_chat.get("cache_history_high_tokens")
    return high if type(high) is int and high > 0 else 0


def history_tokens(messages: list[dict]) -> int:
    """Local estimate, independent of live group context and completion usage."""
    total = count_estimate_tokens(messages)
    for msg in messages:
        for key in ("reasoning_content", "reasoning_details", "extra_content"):
            if msg.get(key):
                total += estimate_tokens(str(msg[key]))
    return total


def history_window(messages: list[dict], max_turns: int) -> HistoryWindow:
    """每条 user 开启一轮，包含其后所有助手、工具消息。兼容数据库已有的头部摘要。"""
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    kept = min(len(starts), max_turns) if max_turns > 0 else len(starts)
    first = starts[0] if starts else len(messages)
    cut = starts[-kept] if kept else first
    return HistoryWindow(
        cut=cut, kept_turns=kept, overflow_turns=len(starts) - kept,
        summary_tokens=history_tokens(messages[:first]),
        overflow_tokens=history_tokens(messages[first:cut]),
    )


def plan_cut(messages: list[dict], max_turns: int, high: int) -> HistoryWindow | None:
    """达到阈值时合并全部溢出轮次。没有新溢出时不反复改写摘要。"""
    if high <= 0 or max_turns <= 0:
        return None
    window = history_window(messages, max_turns)
    if window.overflow_turns and window.pending_tokens >= high:
        return window
    return None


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


def _bounded(text: str, high: int) -> str:
    """摘要本身含消息开销也必须严格小于阈值。"""
    budget = high - 1 - history_tokens([{"role": "assistant", "content": ""}])
    if budget < 0:
        return ""
    text = text.strip()
    if estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip()


async def compact_history(ctx: Context, high: int, summarize, log, step: str) -> bool:
    """Publish the summary and the retained suffix together. Ordinary appends can proceed."""
    if ctx.async_lock.locked():
        log.info(
            "cache_history step=%s state=busy", step,
            extra={"console_brief": ("info", "[历史] 跳过压缩", "已有压缩任务在运行")},
        )
        return False
    async with ctx.async_lock:
        max_turns = ctx.user_max_record
        plan = plan_cut(ctx.messages, max_turns, high)
        if not plan:
            return False
        before = list(ctx.messages)
        role = ctx.play_role
        try:
            text = await summarize(_summarizable(before[:plan.cut]))
            text = _bounded(text, high) if isinstance(text, str) else ""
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
        if (ctx.play_role != role or ctx.user_max_record != max_turns or len(ctx.messages) < len(before)
                or any(m is not ctx.messages[i] for i, m in enumerate(before))):
            log.info(
                "cache_history step=%s state=stale", step,
                extra={"console_brief": ("info", "[历史] 跳过压缩", "上下文已变化，丢弃旧摘要")},
            )
            return False
        summary = {"role": "assistant", "content": text}
        ctx.messages[:plan.cut] = [summary]
        summary_tokens = history_tokens([summary])
        retained = history_tokens(ctx.messages[1:])
        log.info(
            "cache_history step=%s state=commit turns=%s removed_messages=%s before_est=%s after_est=%s "
            "kept_turns=%s overflow_turns=%s summary_est=%s overflow_est=%s new_summary_est=%s high=%s",
            step, plan.kept_turns + plan.overflow_turns, plan.cut,
            plan.pending_tokens + retained, summary_tokens + retained,
            plan.kept_turns, plan.overflow_turns, plan.summary_tokens, plan.overflow_tokens, summary_tokens, high,
            extra={"console_brief": (
                "info", "[历史] 压缩完成",
                f"旧摘要 {plan.summary_tokens:,} + 窗口外 {plan.overflow_tokens:,} → {summary_tokens:,} tokens"
                f" | 完整保留最近 {plan.kept_turns} 轮",
            )},
        )
        return True
