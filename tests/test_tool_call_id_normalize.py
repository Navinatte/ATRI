"""STEP 等供应商流式 tool_calls 的 id/type 聚合回归测试

真实抓到的 STEP(step-5-preview) 分片如下: 首个分片带完整 id/type,
后续分片把 ``id``、``type`` 重复下发为空字符串。
若聚合时无条件覆盖, 最终会产出 ``{"id": "", "type": ""}``,
再回传给上游就会报:
    STEP:     tool_calls.id and tool_calls.type are required
    DeepSeek: unknown variant ``, expected `function`
"""

import asyncio

from atribot.LLMchat.model_api.model_api_basics import (
    normalize_tool_calls,
    repair_tool_call_history,
    sanitize_payload,
)
from atribot.LLMchat.model_api.stream_processor import StreamProcessor

# 真实抓取自 STEP 的分片（arguments 中文本意已替换为等长占位,不影响聚合逻辑）
STEP_CHUNKS = [
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "chatcmpl-tool-8ed09ef59f05fd9e", "type": "function",
             "function": {"name": "web_search", "arguments": "{"}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "", "type": "", "function": {"name": "", "arguments": '"query": '}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "", "type": "", "function": {"name": "", "arguments": '"today news"'}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 0, "id": "", "type": "", "function": {"name": "", "arguments": "}"}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "chatcmpl-tool-855c8d0e51a81ec3", "type": "function",
             "function": {"name": "web_search", "arguments": "{"}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "", "type": "", "function": {"name": "", "arguments": '"query": '}}
        ]}}]
    },
    {
        "choices": [{"index": 0, "delta": {"tool_calls": [
            {"index": 1, "id": "", "type": "", "function": {"name": "", "arguments": '"more"'}}
        ]}}]
    },
    {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
]


async def _aiter(chunks):
    for chunk in chunks:
        yield chunk


def test_step_stream_simple_keeps_id_and_type():
    result = asyncio.run(StreamProcessor.process_stream_simple(_aiter(STEP_CHUNKS)))
    tool_calls = result["choices"][0]["message"]["tool_calls"]

    assert len(tool_calls) == 2
    assert [tc["id"] for tc in tool_calls] == [
        "chatcmpl-tool-8ed09ef59f05fd9e",
        "chatcmpl-tool-855c8d0e51a81ec3",
    ]
    assert all(tc["type"] == "function" for tc in tool_calls)
    assert tool_calls[0]["function"]["name"] == "web_search"
    assert tool_calls[0]["function"]["arguments"] == '{"query": "today news"}'
    assert tool_calls[1]["function"]["arguments"] == '{"query": "more"'


def test_step_stream_chained_handler_keeps_id_and_type():
    processor = StreamProcessor()

    async def run():
        state = processor._create_initial_state()
        handlers = iter(processor.handlers)
        current = next(handlers, None)
        async for chunk in _aiter(STEP_CHUNKS):
            for choice in chunk.get("choices", []):
                delta = choice.get("delta", {})
                while current is not None:
                    if current(delta, state):
                        current = next(handlers, None)
                    else:
                        break
        return state

    state = asyncio.run(run())
    assert [tc["id"] for tc in state["tool_calls"]] == [
        "chatcmpl-tool-8ed09ef59f05fd9e",
        "chatcmpl-tool-855c8d0e51a81ec3",
    ]
    assert all(tc["type"] == "function" for tc in state["tool_calls"])


def test_normalize_tool_calls_fills_missing_fields():
    tool_calls = [
        {"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}},
        {"function": {"name": "web_extract", "arguments": "{}"}},
    ]

    normalized = normalize_tool_calls(tool_calls)

    assert normalized[0]["type"] == "function"
    assert normalized[0]["id"] == "call_web_search"
    assert normalized[1]["type"] == "function"
    assert normalized[1]["id"] == "call_web_extract"


def test_normalize_tool_calls_deduplicates_fallback_ids():
    tool_calls = [
        {"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}},
        {"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}},
    ]

    normalized = normalize_tool_calls(tool_calls)

    assert [tc["id"] for tc in normalized] == ["call_web_search", "call_web_search_1"]
    assert all(tc["type"] == "function" for tc in normalized)


def test_repair_links_tool_message_to_filled_id():
    """id 被补齐后，对应 tool 消息的 tool_call_id 必须同步指向同一个 id"""
    messages = [
        {"role": "user", "content": "搜索"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}}],
        },
        {"role": "tool", "name": "web_search", "tool_call_id": "", "content": "结果"},
    ]

    repaired = repair_tool_call_history(messages)

    call_id = repaired[1]["tool_calls"][0]["id"]
    assert call_id == "call_web_search"
    assert repaired[2]["tool_call_id"] == call_id


def test_repair_pairs_multiple_same_named_tools_in_order():
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "", "type": "function", "function": {"name": "web_search", "arguments": "{}"}},
                {"id": "", "type": "function", "function": {"name": "web_search", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "name": "web_search", "tool_call_id": "", "content": "A"},
        {"role": "tool", "name": "web_search", "tool_call_id": "", "content": "B"},
    ]

    repaired = repair_tool_call_history(messages)

    ids = [tc["id"] for tc in repaired[0]["tool_calls"]]
    assert ids == ["call_web_search", "call_web_search_1"]
    assert repaired[1]["tool_call_id"] == ids[0]
    assert repaired[2]["tool_call_id"] == ids[1]


def test_repair_keeps_existing_tool_call_id():
    messages = [
        {"role": "assistant", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]},
        {"role": "tool", "name": "x", "tool_call_id": "call_1", "content": "ok"},
    ]

    assert repair_tool_call_history(messages) is messages


def test_normalize_tool_calls_noop_when_valid():
    tool_calls = [{"id": "call_1", "type": "function", "function": {"name": "x", "arguments": "{}"}}]

    assert normalize_tool_calls(tool_calls) is tool_calls


def test_sanitize_payload_repairs_history_tool_calls():
    payload = {
        "model": "step-5-preview",
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}}],
            },
            {"role": "tool", "name": "web_search", "tool_call_id": "call_web_search", "content": "ok"},
        ],
    }

    sanitize_payload(payload)

    tool_call = payload["messages"][1]["tool_calls"][0]
    assert tool_call["id"] == "call_web_search"
    assert tool_call["type"] == "function"
    # name 同时被剥离，tool_call_id 与 assistant 侧保持一致
    assert "name" not in payload["messages"][2]
    assert payload["messages"][2]["tool_call_id"] == tool_call["id"]
