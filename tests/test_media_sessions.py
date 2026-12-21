"""Offline checks for OpenCode Go media sessions and safe failure text."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from atribot.common_utils.api_identity import session_uuid_for_user
from atribot.common_utils.file.media_utils import MediaConvertResult
from atribot.LLMchat.media_processor import MediaProcessor
from atribot.LLMchat.model_api.llm_api_account_pool import ai_api_account_pool
from atribot.LLMchat.model_api.universal_async_llm_api import universal_ai_api


class Response:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        if self.status == 400:
            return {"error": {"type": "MissingSessionID"}}
        return {"choices": [{"message": {"content": "description"}}]}

    def raise_for_status(self):
        raise aiohttp.ClientResponseError(
            SimpleNamespace(real_url="https://example.invalid/"), (), status=400, message="Bad Request"
        )


def processor(monkeypatch, pool=False, force_error=False):
    obj = MediaProcessor.__new__(MediaProcessor)
    obj.log = Mock()
    obj._desc_cache_get = AsyncMock(return_value=None)
    obj._desc_cache_put = AsyncMock()
    # Sentinel is the size of a large converted image. No actual media or credentials.
    jpeg = MediaConvertResult("x" * 1193996, "jpeg", "image/jpeg", True)
    monkeypatch.setattr("atribot.LLMchat.media_processor.url_to_image_jpeg", AsyncMock(return_value=jpeg))
    kwargs = {"extra_headers": {"x-opencode-session": "{{session_uuid}}"}}
    api = ai_api_account_pool(["fake"], **kwargs) if pool else universal_ai_api(**kwargs)
    api.log = Mock()
    calls = []

    def post(url, *, headers, json):
        session = (headers or {}).get("x-opencode-session")
        calls.append((session, "user_id" in json))
        return Response(400 if force_error or not session else 200)

    api.client = SimpleNamespace(post=post)
    for kind in ("image", "audio", "video"):
        setattr(obj, f"_{kind}_api", api)
        setattr(obj, f"_{kind}_model", "test")
    return obj, calls, jpeg


@pytest.mark.parametrize("pool", [False, True])
async def test_media_sessions_stable_separate_and_header_only(monkeypatch, pool):
    obj, calls, _ = processor(monkeypatch, pool)
    for kind in ("image", "audio", "video"):
        for _ in range(2):
            desc = await getattr(obj, f"{kind}_to_text")("https://example.invalid/media")
            assert len(desc) == len("description")
            assert desc == "description"
            assert calls[-1] == (session_uuid_for_user(f"media_{kind}"), False)
    assert len(calls) == 6
    assert len({session for session, _ in calls}) == 3
    assert all(session != session_uuid_for_user("u_8") for session, _ in calls)


@pytest.mark.parametrize("kind", ["image", "audio", "video"])
async def test_media_400_never_embeds_bytes_or_raw_errors(monkeypatch, kind):
    obj, calls, jpeg = processor(monkeypatch, force_error=True)
    desc = await getattr(obj, f"{kind}_to_text")("https://example.invalid/media")
    assert len(desc) < 40
    assert "失败" in desc
    assert len(calls) == 1
    obj._desc_cache_put.assert_not_awaited()
    assert "xxx" not in str(obj.log.mock_calls)
    assert "example.invalid" not in desc
    assert len(repr(jpeg)) < 128
    assert len(jpeg.data) == 1193996


async def test_cached_media_needs_no_provider_call(monkeypatch):
    obj, calls, _ = processor(monkeypatch)
    obj._desc_cache_get.return_value = "cached"
    assert await obj.image_to_text("https://example.invalid/1") == "cached"
    assert not calls
