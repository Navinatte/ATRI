"""DeepSeek thinking 模式工具轮次必须回传 reasoning_content

实测(deepseek-flash / deepseek-v4-pro):
    缺少字段      -> 400 "The `reasoning_content` in the thinking mode
                          must be passed back to the API."
    reasoning_content="" -> OK
因此只在字段缺失时补空串，已有思考内容绝不覆盖。
"""

from atribot.LLMchat.model_api.model_api_basics import (
    repair_thinking_tool_history,
    sanitize_payload,
)


def _assistant_with_tool_calls(**extra):
    msg = {
        "role": "assistant",
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "web_search", "arguments": "{}"}}],
    }
    msg.update(extra)
    return msg


def test_fills_missing_reasoning_content():
    messages = [
        {"role": "user", "content": "搜索"},
        _assistant_with_tool_calls(),
        {"role": "tool", "tool_call_id": "call_1", "content": "结果"},
    ]

    repaired = repair_thinking_tool_history(messages)

    assert repaired[1]["reasoning_content"] == ""


def test_keeps_existing_reasoning_content():
    messages = [_assistant_with_tool_calls(reasoning_content="思考过程")]

    repaired = repair_thinking_tool_history(messages)

    assert repaired[0]["reasoning_content"] == "思考过程"


def test_ignores_assistant_without_tool_calls():
    messages = [{"role": "assistant", "content": "普通回复"}]

    assert repair_thinking_tool_history(messages) is messages


def test_sanitize_payload_applies_both_repairs():
    payload = {
        "model": "deepseek-flash",
        "messages": [
            {"role": "user", "content": "搜索"},
            {"role": "assistant", "tool_calls": [
                {"id": "", "type": "", "function": {"name": "web_search", "arguments": "{}"}}]},
            {"role": "tool", "name": "web_search", "tool_call_id": "", "content": "结果"},
        ],
    }

    sanitize_payload(payload)

    assistant = payload["messages"][1]
    tool_msg = payload["messages"][2]
    assert assistant["tool_calls"][0]["id"] == "call_web_search"
    assert assistant["tool_calls"][0]["type"] == "function"
    assert assistant["reasoning_content"] == ""
    assert tool_msg["tool_call_id"] == assistant["tool_calls"][0]["id"]
    assert "name" not in tool_msg
