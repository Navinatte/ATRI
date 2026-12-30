"""Offline regression tests. No network, real users or provider credentials."""

import asyncio
import json
import runpy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from atribot.common_utils.api_identity import derive_chat_api_user_id, session_uuid_for_user
from atribot.core.cache.management_chat_example import ChatManager
from atribot.core.type.context_types import Context, MessageBuilder
from atribot.LLMchat.chat import ChatBasics, GroupChat, PrivateChat
from atribot.LLMchat.history_compaction import compact_history, history_tokens, history_window, plan_cut
from atribot.LLMchat.LLM_supervisor import GenerationRequestSimplify, LLMCoordinator
from atribot.LLMchat.MCP.tool_calls import ToolSchemaCache
from atribot.LLMchat.MCP.tool_model import FunctionTool, ToolSet
from atribot.LLMchat.model_api.cache_probe import CacheStep
from atribot.LLMchat.model_api.llm_api_account_pool import ai_api_account_pool
from atribot.LLMchat.model_api.model_api_basics import sanitize_payload
from atribot.LLMchat.model_api.universal_async_llm_api import universal_ai_api


def turns(n, chars=30):
    ctx = Context(user_max_record=72)
    for i in range(n):
        ctx.add_user_message(f"{i}" + "问" * chars)
        ctx.add_assistant_message("答" * chars)
    return ctx


def test_large_protected_window_and_first_small_overflow_never_trigger():
    ctx = turns(72, 450)
    ctx.total_tokens = 62000  # includes large dynamic group/media context
    assert history_tokens(ctx.messages) > 16000
    assert plan_cut(ctx.messages, 72, 16000) is None
    ctx.add_user_message("73")
    ctx.add_assistant_message("final")
    assert plan_cut(ctx.messages, 72, 16000) is None
    window = history_window(ctx.messages, 72)
    assert (window.cut, window.kept_turns, window.overflow_turns) == (2, 72, 1)
    assert window.pending_tokens == history_tokens(ctx.messages[:2])


async def test_exact_16000_includes_previous_summary_and_excludes_all_72_recent_turns():
    ctx = turns(72, 400)
    ctx.add_assistant_tool_message(None, [{"id": "tool", "function": {"name": "lookup"}}])
    ctx.add_tool_message("lookup", "tool", "protected tool output")
    ctx.add_assistant_message("done", reasoning_details=[{"signature": "protected"}])
    protected = json.dumps(ctx.messages)
    ctx.messages[:0] = [
        {"role": "assistant", "content": "摘" * 1650},  # 995 tokens including message overhead
        {"role": "user", "content": "旧" * 24990},
        {"role": "assistant", "content": ""},
    ]
    summarize = AsyncMock(return_value="新摘要")
    original = json.dumps(ctx.messages)
    assert history_window(ctx.messages, 72).pending_tokens == 15999
    assert not await compact_history(ctx, 16000, summarize, Mock(), "below")
    summarize.assert_not_awaited()
    assert json.dumps(ctx.messages) == original
    ctx.messages[1]["content"] += "旧旧"
    plan = plan_cut(ctx.messages, 72, 16000)
    assert (plan.cut, plan.summary_tokens, plan.overflow_tokens) == (3, 995, 15005)
    prefix = ctx.messages[:plan.cut]
    assert await compact_history(ctx, 16000, summarize, Mock(), "equal")
    assert json.loads(summarize.await_args.args[0]) == prefix
    assert ctx.messages[0] == {"role": "assistant", "content": "新摘要"}
    assert json.dumps(ctx.messages[1:]) == protected
    assert not await compact_history(ctx, 16000, summarize, Mock(), "again")
    summarize.assert_awaited_once()


async def test_repeated_compaction_survives_reload_and_accumulates_only_new_overflow():
    ctx = Context(user_max_record=2)
    for label in "甲乙丙丁":
        ctx.add_user_message(label * 150)
        ctx.add_assistant_message("ok")
    summarize = AsyncMock(side_effect=["摘" * 159, "结" * 5000])
    assert await compact_history(ctx, 200, summarize, Mock(), "first")
    assert history_tokens(ctx.messages[:1]) == 100
    ctx = Context(messages=json.loads(json.dumps(ctx.messages)), user_max_record=2)
    assert not await compact_history(ctx, 200, summarize, Mock(), "reload")
    ctx.add_user_message("戊")
    ctx.add_assistant_message("reply")
    prefix, recent = ctx.messages[:3], ctx.messages[3:]
    assert await compact_history(ctx, 200, summarize, Mock(), "second")
    assert json.loads(summarize.await_args.args[0]) == prefix
    assert ctx.messages[1:] == recent
    assert ctx.messages[0]["content"].startswith("结")
    assert history_tokens(ctx.messages[:1]) < 200
    assert history_window(ctx.messages, 2).overflow_turns == 0


async def test_summary_atomically_replaces_whole_turns_including_previous_summary():
    ctx = turns(30, 60)
    ctx.user_max_record = 4
    ctx.messages.insert(0, {"role": "assistant", "content": "earlier summary"})
    ctx.add_user_message("latest")
    ctx.add_assistant_tool_message("", [{"id": "1", "function": {"name": "fn"}}])
    ctx.add_tool_message("fn", "1", "ok")
    ctx.add_assistant_message("done")
    latest = ctx.messages[-4:]
    previous = list(ctx.messages)
    async def summarize(data):
        assert "earlier summary" in data
        assert "latest" not in data
        assert ctx.messages == previous  # nothing has been removed yet
        assert not await compact_history(ctx, 2000, AsyncMock(), Mock(), "busy")
        ctx.add_user_message("arrived concurrently")
        ctx.add_assistant_message("added reply")
        return "摘要"
    assert await compact_history(ctx, 2000, summarize, Mock(), "id")
    assert ctx.messages[0]["content"].startswith("摘")
    assert ctx.messages[1]["role"] == "user"
    assert ctx.messages[-6:-2] == latest
    assert ctx.messages[-1]["content"] == "added reply"
    assert ctx.messages[1:-2] == previous[-10:]  # three ordinary turns + one turn with tools
    assert plan_cut(ctx.messages, 4, 2000) is None


@pytest.mark.parametrize("failure", ["exception", "empty", "clear", "role", "resize", "cancel"])
async def test_failed_or_stale_summary_never_loses_or_restores_messages(failure):
    ctx = turns(20)
    ctx.user_max_record = 5
    before = list(ctx.messages)
    async def summarize(_):
        if failure == "exception":
            raise RuntimeError()
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "clear":
            ctx.clear()
        if failure == "role":
            ctx.play_role = "new"
        if failure == "resize":
            ctx.user_max_record = 20
        return "  " if failure == "empty" else "old"
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await compact_history(ctx, 500, summarize, Mock(), "x")
    else:
        assert not await compact_history(ctx, 500, summarize, Mock(), "x")
    if failure == "resize":
        assert ctx.user_max_record == 20
    assert ctx.messages == ([] if failure == "clear" else before)
    assert not ctx.async_lock.locked()


def test_sanitize_preserves_old_prefix_and_does_not_modify_shared_messages():
    messages = [{"role": "assistant", "tool_calls": [
        {"function": {"name": "find"}}, {"function": {"name": "find"}}]},
        {"role": "tool", "name": "find", "content": "one"},
        {"role": "tool", "name": "find", "content": "two"}]
    clean = sanitize_payload({"messages": messages})["messages"]
    assert sanitize_payload({"messages": clean})["messages"] == clean
    suffix = [{"role": "user", "content": "more"}] + messages
    extended = sanitize_payload({"messages": messages + suffix})["messages"]
    assert json.dumps(extended[:3]) == json.dumps(clean)
    assert "name" in messages[1] and "id" not in messages[0]["tool_calls"][0]


def coordinator():
    coord = LLMCoordinator.__new__(LLMCoordinator)
    coord.log = Mock()
    common = FunctionTool("lookup", "query")
    speech = FunctionTool("send_speech_message", "speak")
    group = ToolSet(tools=[speech, common], name="group_chat")
    private = ToolSet(tools=[common], name="private_chat")
    cache = ToolSchemaCache(Mock())
    cache.build_tool_description_cache(group.tools)
    presets = {"group_chat": group, "private_chat": private}
    coord.tool_management = NS(
        resolve_toolset=lambda preset: presets[preset], get_openai=cache.get_openai,
        calls=AsyncMock(return_value="ok"), get_deferred_tools_prompt=lambda _: "",
    )
    return coord, group, private


async def test_alignment_never_grants_private_speech_or_other_group_tools():
    coord, group, private = coordinator()
    req = GenerationRequestSimplify("m", [], tool_json=private, align_speech_schema=True)
    other = replace(req, tool_json=group, message_data=NS(group_id=5))
    assert coord._chat_schemas(req) == coord._chat_schemas(other)
    assert [s["function"]["name"] for s in coord._chat_schemas(req)] == ["lookup", "send_speech_message"]
    assert private.names() == ["lookup"]
    assert len(coord._chat_schemas(replace(req, align_speech_schema=False))) == 1
    with pytest.raises(PermissionError):
        await coord._dispatch_tool(req, "send_speech_message", "{}")
    with pytest.raises(PermissionError):
        await coord._dispatch_tool(replace(other, message_data=NS(group_id=None)), "send_speech_message", "{}")
    coord.tool_management.calls.assert_not_awaited()
    assert await coord._dispatch_tool(other, "send_speech_message", "{}") == "ok"
    group.add_tool(FunctionTool("unrelated", "unrelated"))
    assert len(coord._chat_schemas(req)) == 1


def manager():
    mgr = ChatManager.__new__(ChatManager)
    mgr.private_dict = {}
    mgr.play_role_list = {"none": "static"}
    mgr.default_play_role = "none"
    mgr.private_max_record = 72
    mgr.lifecycle_manager = NS(get_user_context=AsyncMock(return_value=None))
    return mgr


async def test_concurrent_private_and_group_first_load_share_context():
    mgr = manager()
    barrier = asyncio.Barrier(2)
    async def load(_):
        await barrier.wait()
        return None
    mgr.lifecycle_manager.get_user_context = load
    a, b = await asyncio.gather(mgr.get_private_context(5), mgr.get_private_context(5))
    assert a is b is mgr.private_dict[5]


class FakeResponse:
    status = 200

    def __init__(self, msg, usage):
        self.msg, self.usage = msg, usage

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return {"choices": [{"message": self.msg}], "usage": self.usage}

    @property
    def content(self):
        async def chunks():
            yield ("data: " + json.dumps({"choices": [{"delta": self.msg, "finish_reason": "stop"}]})).encode()
            yield ("data: " + json.dumps({"choices": [], "usage": self.usage})).encode()
            yield b'data: {"choices":[],"usage":null}'
            yield b'data: [DONE]'
        return chunks()


def fake_api(responses, pool=False):
    kwargs = {"extra_headers": {"x-opencode-session": "{{session_uuid}}"}}
    api = ai_api_account_pool(["fake-key"], **kwargs) if pool else universal_ai_api(**kwargs)
    api.log = Mock()
    api.client = NS(post=Mock(side_effect=responses))
    return api


def read_rows(api):
    return [json.loads(call.args[1]) for call in api.log.info.call_args_list if call.args[0] == "cache_http %s"]


@pytest.mark.parametrize("stream,pool", [(True, False), (True, True), (False, False), (False, True)])
async def test_each_http_post_is_counted_once_with_missing_separate_from_zero(stream, pool):
    coord, _, private = coordinator()
    first = FakeResponse({"tool_calls": [{"id": "i", "type": "function",
        "function": {"name": "lookup", "arguments": "{}"}}]}, {"prompt_tokens": 100})
    last = FakeResponse({"content": "ok"}, {"prompt_tokens": 120, "prompt_tokens_details": {"cached_tokens": 0},
        "opencode": {"tokens": {"cache_read": 0, "input": 120}}, "cost": 0.1})
    api = fake_api([first, last], pool)
    req = GenerationRequestSimplify(
        "m", [{"role": "system", "content": "secret-system"}],
        increment_messages=[{"role": "user", "content": "secret-content"}],
        user_id="u_98765", parameter={"stream": stream}, model_api=api, tool_json=private,
        cache_step=CacheStep("step", "private", "test"),
    )
    resp = await coord.run(req)
    assert resp.metadata["prompt_tokens"] == 120
    rows = read_rows(api)
    assert [r["seq"] for r in rows] == [1, 2]
    assert [r["tool_round"] for r in rows] == [0, 1]
    assert [r["cached"] for r in rows] == [None, 0]
    assert rows[1]["common_n"] == 2 and rows[1]["cost_usd"] == 0.1
    assert rows[1]["read"] == 0 and rows[1]["input"] == 120
    assert all(s not in json.dumps(rows) for s in ("secret-", "u_98765", "fake-key", session_uuid_for_user("u_98765")))
    for call in api.client.post.call_args_list:
        assert "user_id" not in call.kwargs["json"]
        assert call.kwargs["headers"]["x-opencode-session"] == session_uuid_for_user(req.user_id)


async def test_retry_separates_transport_json_and_fallback():
    coord, _, private = coordinator()
    api = fake_api([asyncio.TimeoutError(), FakeResponse({"content": "ok"}, {})])
    req = GenerationRequestSimplify("m", [], increment_messages=[{"role": "user", "content": "x"}],
        parameter={"stream": False}, cache_step=CacheStep("step", "private", "primary"),
        supplier_name="backup", tool_json=private, user_id="u_2")
    req = ChatBasics._append_json_reminder(req, "retry")
    await coord._get_assistant_message_with_retry(req, Context(messages=req.increment_messages), api)
    rows = read_rows(api)
    assert [r["http_retry"] for r in rows] == [0, 1]
    assert rows[0]["error"] == "TimeoutError"
    assert all(r["json_retry"] == 1 and r["fallback"] and r["cached"] is None for r in rows)


@pytest.mark.parametrize("max_record,high", [(72, 20000), (2, 20)])
async def test_group_private_group_use_one_history_and_session(monkeypatch, max_record, high):
    coord, _, _ = coordinator()
    mgr = manager()
    mgr.private_max_record = max_record
    monkeypatch.setattr("atribot.LLMchat.chat.build_prompt", lambda: None)
    high_usage = {"prompt_tokens": 59000, "completion_tokens": 2000, "total_tokens": 61000}
    api = fake_api([FakeResponse({"content": '{"actions":[{"decision":"silence"}]}'}, high_usage)] * 3)
    cfg = NS(ai_chat={"cache_history_high_tokens": high, "cache_align_speech_schema": True},
             model=NS(connect=NS(supplier="primary", model_name="m", user_global_context=True),
                      chat_parameter={"stream": True}, standby_model=[]))
    kwargs = dict(llm_supervisor=coord, media_processor=None,
        llm_supplier=NS(connections={"primary": NS(connection_object=api, model_dict={"m": {}})}),
        memory_system=NS(summarize_context=AsyncMock(return_value="摘要")), token_manager=NS(record_token_usage=AsyncMock()),
        chat_manager=mgr, skills_manager=NS(prompt="skills"), user_system=None,
        emoji_core=NS(emoji_file_dict={}), tool_calls_mgr=coord.tool_management, config=cfg, log=Mock())
    group, private = GroupChat(**kwargs), PrivateChat(**kwargs)
    group.prompt_structure = private.prompt_structure = AsyncMock(return_value=MessageBuilder().add_text("dynamic"))
    event = NS(user_id=8, group_id=10, llm_formatted_message="msg", event=NS(message_id=2),
               send_client=NS(set_msg_emoji_like=AsyncMock()))
    await group.step(event, "one", 10)
    event.group_id = None
    await private.step(event, "two")
    summarize = kwargs["memory_system"].summarize_context
    summarize.assert_not_awaited()
    context = mgr.private_dict[8].chat_context
    previous = list(context.messages)
    event.group_id = 11
    await group.step(event, "three", 11)
    rows = read_rows(api)
    assert [r["scene"] for r in rows] == ["group", "private", "group"]
    assert [r["base_n"] for r in rows] == [1, 3, 5]
    assert all(len({r[k] for r in rows}) == 1 for k in ("tools", "session", "system"))
    assert rows[1]["common_n"] == 1 and rows[2]["common_n"] == 3
    assert derive_chat_api_user_id(11, 8, True) != derive_chat_api_user_id(11, 9, True)
    if max_record == 2:
        summarize.assert_awaited_once()
        assert json.loads(summarize.await_args.args[0])[0] == previous[0]
        assert "two" not in summarize.await_args.args[0]
        assert context.messages[0] == {"role": "assistant", "content": "摘要"}
        assert context.messages[1:3] == previous[2:]
        assert "three" in context.messages[3]["content"]
    else:
        assert len(context.messages) == 6
        summarize.assert_not_awaited()
    assert rows[0]["history_est"] == 0 < rows[1]["history_est"] < rows[2]["history_est"]


@pytest.mark.parametrize("use_global,kept", [(True, 3), (False, 2)])
async def test_chat_info_shows_selected_history_and_separate_live_group(monkeypatch, use_global, kept):
    mgr = manager()
    mgr.group_dict = {}
    mgr.group_max_record, mgr.private_max_record, mgr.LLM_max_record = 72, 3, 2
    mgr.initiative_white_list = mgr.information_extraction = []
    mgr.lifecycle_manager.get_group_context = AsyncMock(return_value=None)
    group = await mgr.get_group_context(10)
    for i in range(75):
        await group.add_group_chat_event(NS(event=NS(llm_formatted_message=str(i))))
    assert [m.llm_formatted_message for m in group.messages] == list(map(str, range(3, 75)))
    private = await mgr.get_private_context(8)
    ctx = (private if use_global else group).chat_context
    assert ctx.user_max_record == kept
    ctx.add_assistant_message("摘" * 50)
    for _ in range(kept + 1):
        ctx.add_user_message("问" * 150)
        ctx.add_assistant_message("ok")
    ctx.total_tokens = 71000
    config = NS(model=NS(connect=NS(user_global_context=use_global)), ai_chat={"cache_history_high_tokens": 16000})
    send = NS(send_group_merge_text=AsyncMock())
    command = Mock()
    command.flag.return_value = command.argument.return_value = lambda fn: fn
    services = {"config": config, "ChatManager": mgr, "SendMessage": send, "CommandSystem": command}
    container = Mock()
    container.get.side_effect = services.get
    monkeypatch.setattr("atribot.core.service_container.container", container)
    runpy.run_module("atribot.commands.interior.ai_context")
    handler = command.register_command.return_value.call_args.args[0]
    await handler(NS(group_id=10, user_id=8), "info")
    message = send.send_group_merge_text.await_args.kwargs["message"]
    assert "实时群消息 72/72 条" in message
    assert "上次摘要约 35 tokens" in message and "窗口外原文 1 轮，约 100 tokens" in message
    assert f"完整保留 {kept}/{kept} 轮" in message and "135/16,000 tokens" in message
    assert "71,000 tokens" in message and "已满" not in message


@pytest.mark.parametrize("high,expected", [(0, 84), (16000, 1), (20000, 0)])
async def test_synthetic_120_turns_long_group_tail(high, expected):
    ctx = Context(user_max_record=72)
    log = Mock()
    cuts = 0
    for i in range(1, 121):
        incoming = 13500 + history_tokens(ctx.messages) + 14000
        ctx.add_user_message(chr(0x4e00 + i) * 250)
        ctx.add_assistant_message("答" * 400)
        ctx.total_tokens = incoming + 500
        summary = chr(0x4e00 + i) * 500
        if high:
            cuts += await compact_history(ctx, high, AsyncMock(return_value=summary), log, str(i))
            assert sum(m["role"] == "user" for m in ctx.messages) >= min(i, 72)
            if high == 16000:
                # 400 tokens per turn. 40 overflow turns reach the threshold at turn 112.
                assert cuts == int(i >= 112)
        elif ctx.record_validity_check():
            ctx.messages.insert(0, {"role": "assistant", "content": summary})
            cuts += 1
    assert cuts == expected
