"""工具必填参数缺失时的可读反馈与 schema required 字段回归测试

背景: 网关(本地 OpenAI 兼容层)会静默吞掉未在 ``required`` 中声明的必填参数,
表现为 ``main() missing 1 required positional argument: 'text'`` 这类
Python ``TypeError`` 直接抛给模型, 模型看不懂只能盲目重试直到死循环。
这里覆盖两处修复:
1. tool_json / register_tool 支持 ``required``, 并原样透传到三种 API schema
2. LocalTool.execute 在缺参时返回可读提示, 而不是抛 TypeError
"""

from logging import getLogger

import pytest

from atribot.LLMchat.MCP.tool_calls import ToolSchemaCache, ToolRegistry
from atribot.LLMchat.MCP.tool_model import LocalTool


async def _handler(text: str, emotion: str = "高兴", speed: float = 1.0):
    return f"{text}|{emotion}|{speed}"


def _make_tool(required: list[str] | None = None) -> LocalTool:
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "emotion": {"type": "string"},
            "speed": {"type": "number"},
        },
    }
    if required is not None:
        parameters["required"] = required
    return LocalTool(
        name="send_speech_message",
        description="发送语音",
        handler=_handler,
        parameters=parameters,
    )


# ---------- LocalTool.execute 缺参反馈 ----------


@pytest.mark.asyncio
async def test_missing_required_arg_returns_readable_hint():
    tool = _make_tool(["text"])
    result = await tool.execute(message_data=None, emotion="高兴", speed=1.0)

    assert isinstance(result, str)
    assert "缺少必填参数" in result
    assert "text" in result
    assert "emotion" in result
    # 提示里不应泄露内部注入的 message_data
    assert "message_data" not in result


@pytest.mark.asyncio
async def test_all_required_args_present_executes_normally():
    tool = _make_tool(["text"])
    result = await tool.execute(message_data=None, text="やあ", speed=1.0)

    assert result == "やあ|高兴|1.0"


@pytest.mark.asyncio
async def test_optional_only_missing_still_executes():
    """未声明 required 且参数都有默认值时，不应被缺参检查拦截"""

    async def optional_handler(text: str = "默认"):
        return text

    tool = LocalTool(
        name="optional_tool",
        description="d",
        handler=optional_handler,
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
    )
    assert await tool.execute(message_data=None) == "默认"


# ---------- required 字段透传到三种 schema ----------


@pytest.mark.parametrize("omit_empty", [False, True])
def test_openai_schema_carries_required(omit_empty):
    cache = ToolSchemaCache(getLogger("test_required"))
    cache.build_tool_description_cache([_make_tool(["text"])])

    params = cache.get_openai(omit_empty)[0]["function"]["parameters"]
    assert params["required"] == ["text"]


def test_anthropic_schema_carries_required():
    cache = ToolSchemaCache(getLogger("test_required"))
    cache.build_tool_description_cache([_make_tool(["text"])])

    schema = cache.get_anthropic()[0]["input_schema"]
    assert schema["required"] == ["text"]


def test_google_schema_carries_required():
    cache = ToolSchemaCache(getLogger("test_required"))
    cache.build_tool_description_cache([_make_tool(["text"])])

    params = cache.get_google()["function_declarations"][0]["parameters"]
    assert params["required"] == ["text"]


# ---------- ToolRegistry.add_func / register_tool 支持 required ----------


def test_add_func_writes_required_into_parameters():
    registry = ToolRegistry(getLogger("test_required"))
    registry.add_func(
        name="send_speech_message",
        func_args={"text": {"type": "string"}},
        desc="发送语音",
        handler=_handler,
        required=["text"],
    )

    tool = registry.get_func("send_speech_message")
    assert tool.parameters["required"] == ["text"]


def test_add_func_without_required_keeps_field_absent():
    registry = ToolRegistry(getLogger("test_required"))
    registry.add_func(
        name="legacy_tool",
        func_args={"text": {"type": "string"}},
        desc="旧工具",
        handler=_handler,
    )

    tool = registry.get_func("legacy_tool")
    assert "required" not in tool.parameters


def test_register_tool_decorator_accepts_required():
    @ToolRegistry.register_tool(
        name="_test_required_tool",
        description="测试用",
        properties={"task": {"type": "string"}},
        required=["task"],
    )
    async def _tmp(task: str):
        return task

    registered = [tj for tj, fn in ToolRegistry._registry if tj["name"] == "_test_required_tool"]
    try:
        assert registered and registered[0]["required"] == ["task"]
    finally:
        ToolRegistry._registry = [
            item for item in ToolRegistry._registry if item[0].get("name") != "_test_required_tool"
        ]
