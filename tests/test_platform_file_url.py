"""平台发送客户端 _resolve_file_url 对 Path 入参的兼容性测试

TTS 的 ``get_tts_path`` 返回 ``pathlib.Path``，旧实现直接 ``url.startswith(...)``
会抛 ``'WindowsPath' object has no attribute 'startswith'``。
"""

import os
from pathlib import Path

import pytest

from atribot.core.platform.luckylillia.send import LuckyLilliaSendClient
from atribot.core.platform.onebot.send import OneBotSendClient

REL_PATH = Path("audio") / "1.wav"


def _bare(cls):
    """绕过 __init__（它会访问配置容器），只保留被测方法需要的状态"""
    obj = object.__new__(cls)
    obj.file_paths = None
    return obj


@pytest.mark.asyncio
async def test_onebot_accepts_path_object():
    client = _bare(OneBotSendClient)
    result = await client._resolve_file_url(
        REL_PATH, default=False, local_Path_type=True, base_dir="audio"
    )
    assert isinstance(result, str)
    assert result == f"file://{REL_PATH}"


@pytest.mark.asyncio
async def test_luckylillia_accepts_path_object():
    client = _bare(LuckyLilliaSendClient)
    result = await client._resolve_file_url(
        REL_PATH, default=False, local_Path_type=True, base_dir="audio"
    )
    assert isinstance(result, str)
    assert result == str(REL_PATH)


@pytest.mark.asyncio
async def test_absolute_path_object_passthrough():
    client = _bare(LuckyLilliaSendClient)
    abs_path = Path(os.path.abspath(REL_PATH))
    result = await client._resolve_file_url(
        abs_path, default=False, local_Path_type=True, base_dir="audio"
    )
    assert result == str(abs_path)
