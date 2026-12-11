"""模型回复不是 JSON 时的纠错重试逻辑测试

日志中出现的 ``返回json解析不正确:<class 'str'>`` 是因为模型直接输出了纯文本
（例如 ``[CQ:reply,id=...]哇呀…``）。这里覆盖新增的两个辅助方法：
- ``_parse_response_json``: 把回复文本解析成 ``{"actions": [...]}``
- ``_append_json_reminder``: 把纠错提示追加到增量消息，供重试使用
"""

import pytest

from atribot.LLMchat.LLM_supervisor import GenerationRequestSimplify
from atribot.LLMchat.chat import JSON_FORMAT_REMINDER, ChatBasics


def test_parse_actions_wrapper():
    parsed, raw = ChatBasics._parse_response_json(
        ['```json\n{"actions": [{"decision": "speak", "content": "hi"}]}\n```']
    )
    assert raw
    assert parsed == {"actions": [{"decision": "speak", "content": "hi"}]}


def test_parse_bare_decision():
    parsed, _ = ChatBasics._parse_response_json(
        ['{"decision": "silence", "reason": "不用回复"}']
    )
    assert parsed == {"actions": [{"decision": "silence", "reason": "不用回复"}]}


def test_parse_plain_text_returns_none():
    """真实出现过的纯文本回复，应当解析失败以便触发重试"""
    parsed, raw = ChatBasics._parse_response_json(
        ["[CQ:reply,id=-1594993603]哇呀…被盯、盯着看了啦！"]
    )
    assert parsed is None
    assert raw.startswith("[CQ:reply")


def test_parse_multiple_segments_merged():
    parsed, _ = ChatBasics._parse_response_json(
        [
            '{"actions": [{"decision": "speak", "content": "a"}]}',
            "",
            '{"actions": [{"decision": "update", "content": "b"}]}',
        ]
    )
    assert [a["decision"] for a in parsed["actions"]] == ["speak", "update"]


def test_parse_filters_non_dict_actions():
    parsed, _ = ChatBasics._parse_response_json(
        ['{"actions": [{"decision": "speak"}, "oops", 42]}']
    )
    assert parsed == {"actions": [{"decision": "speak"}]}


def test_append_json_reminder_appends_user_message():
    request = GenerationRequestSimplify(
        model="m",
        messages=[],
        increment_messages=[{"role": "user", "content": "原始消息"}],
    )
    new_request = ChatBasics._append_json_reminder(request, JSON_FORMAT_REMINDER)

    assert new_request is not request
    assert len(new_request.increment_messages) == 2
    assert new_request.increment_messages[0]["content"] == "原始消息"
    assert new_request.increment_messages[1] == {
        "role": "user",
        "content": JSON_FORMAT_REMINDER,
    }
    # 原请求不被修改
    assert len(request.increment_messages) == 1


def test_append_json_reminder_handles_none_increment():
    request = GenerationRequestSimplify(model="m", messages=[], increment_messages=None)
    new_request = ChatBasics._append_json_reminder(request, JSON_FORMAT_REMINDER)
    assert new_request.increment_messages == [
        {"role": "user", "content": JSON_FORMAT_REMINDER}
    ]
