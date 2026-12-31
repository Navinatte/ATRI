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
from atribot.LLMchat.model_api.cache_probe import CacheStep, cache_brief, observe_post, trace_call, usage_cache_counts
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


def test_usage_cache_counts_supports_standard_deepseek_and_billing_shapes():
    assert usage_cache_counts({"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500}}) == (
        1500, 2000, "usage",
    )
    assert usage_cache_counts({
        "prompt_tokens": 358,
        "prompt_tokens_details": {"cached_tokens": 320},
        "prompt_cache_hit_tokens": 320,
    }) == (320, 358, "usage")
    assert usage_cache_counts({
        "prompt_tokens": 100,
        "prompt_cache_hit_tokens": 80,
    }) == (80, 100, "usage")
    assert usage_cache_counts({
        "prompt_tokens": 100,
        "opencode": {"tokens": {"input": 100, "cache_read": 700, "cache_write_5m": 150, "cache_write_1h": 50}},
    }) == (700, 1000, "billing")
    assert usage_cache_counts({"prompt_tokens": 100}) == (None, 100, None)
    assert usage_cache_counts({}) == (None, None, None)
    assert usage_cache_counts(None) == (None, None, None)


def test_chat_cache_hit_tokens_only_uses_same_unit_usage():
    response = SimpleNamespace(metadata={"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1500}})
    assert ChatBasics._cache_hit_tokens(response) == 1500
    response = SimpleNamespace(metadata={"prompt_tokens": 100, "opencode": {"tokens": {"input": 100, "cache_read": 700}}})
    assert ChatBasics._cache_hit_tokens(response) is None
    assert ChatBasics._cache_hit_tokens(SimpleNamespace(metadata={})) is None
    assert ChatBasics._cache_hit_tokens(SimpleNamespace()) is None


@pytest.fixture
def token_command(monkeypatch):
    import runpy
    from unittest.mock import Mock

    from atribot.commands.bromidic.token_report import render_report
    from atribot.core.command.command_parsing import CommandSystem
    from atribot.core.platform.onebot.message_event import OneBotMessageEvent
    from atribot.core.platform.onebot.send import OneBotSendClient
    from atribot.core.service_container import container

    # 保留命令解析、角色选择、统计汇总以及真实 OneBot 消息序列化，隔离数据库和网络。
    monkeypatch.setattr(container, "get_by_type", Mock())
    command = CommandSystem()
    tokens = AsyncMock()
    usage = {"prompt_tokens": 100000, "completion_tokens": 2500, "cached_tokens": 80000, "cache_prompt_tokens": 100000}
    tokens.get_period_token_statistics.return_value = dict(usage, total_tokens=102500)
    tokens.get_model_token_breakdown.return_value = [dict(usage, model="m1", model_total=102500)]
    chat = AsyncMock()
    chat.get_private_context.return_value = SimpleNamespace(play_roles="洛可可")
    config = Mock()
    config.model.connect.user_global_context = True
    services = {
        "CommandSystem": command, "TokenManager": tokens, "ChatManager": chat, "config": config,
    }
    monkeypatch.setattr(container, "get", services.__getitem__)
    render = Mock(wraps=render_report)
    monkeypatch.setattr("atribot.commands.bromidic.token_report.render_report", render)
    runpy.run_module("atribot.commands.bromidic.token_command")

    client = object.__new__(OneBotSendClient)
    client._send_impl = AsyncMock(return_value={"status": "ok"})
    event = OneBotMessageEvent(
        SimpleNamespace(time=0, user_id=42, group_id=100, pure_text="/token"), send_client=client,
    )
    return SimpleNamespace(
        dispatch=command.dispatch_command, event=event, send=client._send_impl,
        tokens=tokens, chat=chat, config=config, render=render,
    )


@pytest.mark.parametrize(("text", "group", "user"), [
    ("/token", None, 42), ("/tokens --user 73", None, 73), ("/token -g 82", 82, None),
])
async def test_token_command_reports_cache_hit(token_command, text, group, user):
    from base64 import b64decode
    from io import BytesIO

    from PIL import Image

    cmd = token_command
    cmd.event.event.pure_text = text
    cmd.event.set_extra("group_context", SimpleNamespace(play_roles="ATRI"))
    await cmd.dispatch(cmd.event)

    cmd.chat.get_private_context.assert_awaited_once_with(42)
    cmd.tokens.get_period_token_statistics.assert_awaited_once_with(user_id=user, group_id=group, days=30)
    cmd.tokens.get_model_token_breakdown.assert_awaited_once_with(user_id=user, group_id=group, days=7)
    _, kind, target, report = cmd.render.call_args.args
    assert (kind, target) == (("群", group) if group else ("用户", user))
    for stats in (report.period, report.models[0]):
        assert (stats.cached, stats.hit_rate, stats.uncached, stats.output) == (80000, 80, 20000, 2500)
    cmd.send.assert_awaited_once()
    action, payload = cmd.send.await_args.args
    assert action == "send_group_msg" and payload["group_id"] == 100
    segment, = payload["message"]
    assert segment["type"] == "image"
    url = segment["data"]["file"]
    assert url.startswith("base64://")
    with Image.open(BytesIO(b64decode(url.removeprefix("base64://"), validate=True))) as card:
        assert card.format == "PNG" and card.size == (1920, 1080)
        card.verify()


async def test_token_command_follows_role_changes_with_default_fallback(token_command):
    cmd = token_command
    cmd.config.model.connect.user_global_context = False
    context = SimpleNamespace(play_roles="未制作的人设")
    cmd.event.set_extra("group_context", context)
    await cmd.dispatch(cmd.event)
    assert cmd.render.call_args.args[0].portrait == "猫娘ATRI.png"
    fallback_segment, = cmd.send.await_args.args[1]["message"]
    assert fallback_segment["type"] == "image"

    images = [fallback_segment["data"]["file"]]
    for role, portrait in (("洛可可", "洛可可.png"), ("Molili", "Molili.png")):
        context.play_roles = role
        await cmd.dispatch(cmd.event)
        assert cmd.render.call_args.args[0].portrait == portrait
        segment, = cmd.send.await_args.args[1]["message"]
        assert segment["type"] == "image"
        images.append(segment["data"]["file"])
    assert len(set(images)) == 3
    cmd.chat.get_private_context.assert_not_awaited()
    cmd.chat.get_group_context.assert_not_awaited()
    assert cmd.render.call_count == 3


async def test_token_command_preserves_unknown_cache_in_private_message(token_command):
    cmd = token_command
    cmd.config.model.connect.user_global_context = False
    cmd.event.group_id = None
    cmd.tokens.get_period_token_statistics.return_value = {"prompt_tokens": 100}
    cmd.tokens.get_model_token_breakdown.return_value[0]["cached_tokens"] = 0
    await cmd.dispatch(cmd.event)
    report = cmd.render.call_args.args[-1]
    assert report.period.cached is None and report.period.uncached is None
    assert report.models[0].hit_rate == 0 and report.models[0].uncached == 100000
    cmd.send.assert_awaited_once()
    action, payload = cmd.send.await_args.args
    assert action == "send_private_msg" and payload["user_id"] == 42
    segment, = payload["message"]
    assert segment["type"] == "image" and segment["data"]["file"].startswith("base64://")


async def test_token_command_reports_failed_send(token_command):
    cmd = token_command
    cmd.send.return_value = {"status": "failed"}
    await cmd.dispatch(cmd.event)
    assert cmd.send.await_count == 2
    error, = cmd.send.await_args.args[1]["message"]
    assert error["type"] == "text" and "发送失败" in error["data"]["text"]
