"""验证发往 OpenAI 兼容接口前剥离消息 ``name`` 字段

Google Gemini 原生 contents 只有 user/model 两种角色，不支持具名参与者，
OpenAI 兼容层遇到 ``messages[i].name`` 会返回 400
``google cannot preserve named conversation participants``。
"""

from atribot.LLMchat.model_api.model_api_basics import (
    sanitize_payload,
    strip_unsupported_message_names,
)


def test_strip_name_on_tool_message():
    messages = [
        {"role": "user", "content": "你好"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "call_1", "function": {"name": "web_search", "arguments": "{}"}}],
        },
        {
            "role": "tool",
            "name": "web_search",
            "tool_call_id": "call_1",
            "content": "结果",
        },
    ]

    cleaned = strip_unsupported_message_names(messages)

    assert "name" not in cleaned[2]
    # tool_call_id 必须保留，结果匹配依赖它
    assert cleaned[2]["tool_call_id"] == "call_1"
    assert cleaned[2]["content"] == "结果"
    # 未受影响的消息保持原样
    assert cleaned[0] == messages[0]
    assert cleaned[1]["tool_calls"][0]["function"]["name"] == "web_search"


def test_strip_name_keeps_other_fields():
    messages = [
        {"role": "assistant", "name": "ATRI", "content": "hi", "reasoning_content": "思考"},
    ]

    cleaned = strip_unsupported_message_names(messages)

    assert cleaned[0] == {"role": "assistant", "content": "hi", "reasoning_content": "思考"}


def test_returns_same_object_when_no_name():
    messages = [{"role": "user", "content": "你好"}]

    assert strip_unsupported_message_names(messages) is messages


def test_handles_non_list_input():
    assert strip_unsupported_message_names(None) is None


def test_sanitize_payload_ignores_payload_without_messages():
    payload = {"model": "gemini-4-argon", "input": "hi"}

    assert sanitize_payload(payload) == {"model": "gemini-4-argon", "input": "hi"}


def test_sanitize_payload_strips_nested_messages():
    payload = {
        "model": "gemini-4-argon",
        "messages": [
            {"role": "tool", "name": "memory_search", "tool_call_id": "c1", "content": "ok"},
        ],
    }

    sanitize_payload(payload)

    assert "name" not in payload["messages"][0]
    assert payload["messages"][0]["tool_call_id"] == "c1"
