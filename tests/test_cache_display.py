"""Verify concise terminal output and machine-readable cache logs offline."""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from atribot.core.logger import Logger
from atribot.core.type.context_types import Context
from atribot.LLMchat.chat import ChatBasics
from atribot.LLMchat.history_compaction import compact_history
from atribot.LLMchat.model_api.cache_probe import CacheStep, cache_brief, observe_post, trace_call
from tools.cache_report import parse_http, records


def test_opencode_zero_read_is_a_known_miss():
    row = dict(scene="group", prompt=34145, cached=None, input=34145, read=0,
               write5m=0, write1h=0, cost_usd=0.05703, ms=11732)
    assert cache_brief(row) == (
        "warning", "[缓存] 未命中 0.00%", "0/34,145（计费） | 群聊·首轮 | $0.05703 | 11.73s",
    )


def test_count_cache_writes_in_billed_total_and_prefer_native_usage():
    row = dict(scene="private", input=100, read=700, write5m=150, write1h=50,
               tool_round=2, fallback=True, json_retry=1, model_retry=2, http_retry=3, cost_usd=0)
    tone, title, details = cache_brief(row)
    assert (tone, title) == ("success", "[缓存] 命中 70.00%")
    assert details == "700/1,000（计费） | 私聊·工具第2轮·备用·JSON重试1·模型重试2·HTTP重试3 | $0"
    row.update(prompt=200, cached=0)
    assert cache_brief(row)[1] == "[缓存] 未命中 0.00%"
    row["cached"] = 180
    assert cache_brief(row)[1:] == ("[缓存] 命中 90.00%", "180/200 | " + details.split(" | ", 1)[1])
    assert cache_brief(dict(prompt=100000, cached=1))[1] == "[缓存] 命中 <0.01%"


@pytest.mark.parametrize("row", [
    {}, dict(prompt=0, cached=0), dict(prompt=100, cached=101), dict(prompt=100, cached=-1),
    dict(prompt=100, cached=False), dict(prompt=100, input=100, read=0, write5m=0),
    dict(input=0, read=0, write5m=0, write1h=0),
])
def test_no_false_miss_without_reliable_counters(row):
    assert cache_brief(row)[:2] == ("info", "[缓存] 未上报")
    assert cache_brief(dict(row, error="TimeoutError"))[:2] == ("error", "[缓存] 请求失败")


async def test_real_handlers_keep_raw_events_out_of_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    logger = Logger("test-cache-" + uuid4().hex).get_logger()
    logger.propagate = False
    log = logger.getChild("ModelAPI")
    uid = uuid4().hex
    step = CacheStep(uid, "group", "test")
    request = SimpleNamespace(cache_step=step, supplier_name=None, increment_messages=[], messages=[])
    payload = {"model": "m", "messages": [{"role": "user", "content": "secret-body"}]}
    headers = {"x-opencode-session": "secret-id"}
    usage = {"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500}}
    try:
        with trace_call(request, [], 0):
            async with observe_post(log, payload, headers, 0) as observe:
                observe({"usage": usage})
            ChatBasics._log_cache_hit(uid, SimpleNamespace(metadata=usage), logger)
            async with observe_post(log, payload, headers, 0) as observe:
                observe({"usage": {"prompt_tokens": 100, "opencode": {"tokens": {
                    "input": 100, "cache_read": 0, "cache_write_5m": 0, "cache_write_1h": 0,
                }}}})
            async with observe_post(log, payload, headers, 0):
                pass
            with pytest.raises(TimeoutError):
                async with observe_post(log, payload, headers, 1):
                    raise TimeoutError()
        ctx = Context(user_max_record=2)
        for _ in range(5):
            ctx.add_user_message("hello")
            ctx.add_assistant_message("答" * 300)
        assert await compact_history(ctx, 500, AsyncMock(return_value="摘要"), logger, uid)
        logger.info("普通日志")
    finally:
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()

    terminal = capsys.readouterr().out
    for code, status in (("1;32", "命中 75.00%"), ("1;33", "未命中 0.00%"),
                         ("1;36", "未上报"), ("31;1", "请求失败")):
        assert f"\x1b[{code}m[缓存] {status}\x1b[0m" in terminal
    assert terminal.count("[缓存]") == 4
    assert "[历史] 压缩完成" in terminal and "普通日志" in terminal
    assert "旧摘要 0 + 窗口外 573 → 6 tokens" in terminal and "完整保留最近 2 轮" in terminal
    assert all(s not in terminal for s in ("cache_http", "cache_history", uid, "前缀缓存命中", "session"))
    assert re.search(r"\d\d:\d\d:\d\d .*1,500/2,000 .*群聊·首轮", terminal)

    path = tmp_path / "atribot" / "log" / "atri_log_"
    raw = path.read_text(encoding="utf-8")
    assert "前缀缓存命中 1500/2000" in raw and "普通日志" in raw
    assert "\x1b" not in raw and "[缓存]" not in raw
    assert all(s not in raw + terminal for s in ("secret-body", "secret-id"))
    rows, history = parse_http(records(path, "", "99"))
    assert len(rows) == 4 and history == {"commit": 1}
    assert rows[uid, 1]["cached"] == 1500
    assert rows[uid, 2]["cached"] is None and rows[uid, 2]["read"] == 0
    assert rows[uid, 3]["read"] is None
    assert rows[uid, 4]["error"] == "TimeoutError"
