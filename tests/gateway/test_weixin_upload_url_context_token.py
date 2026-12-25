"""Regression for #130: Weixin ``getUploadUrl`` must carry the conversation's
``context_token`` so the upload is bound to the current session."""

from unittest.mock import AsyncMock

import pytest

from plugins.platforms.weixin import adapter as weixin


def _upload_url_kwargs():
    return dict(
        base_url="https://x",
        token="t",
        to_user_id="u",
        media_type=1,
        filekey="k",
        rawsize=1,
        rawfilemd5="m",
        filesize=16,
        aeskey_hex="a",
    )


@pytest.mark.asyncio
async def test_get_upload_url_sends_context_token_when_known(monkeypatch):
    post = AsyncMock(return_value={"upload_param": "p"})
    monkeypatch.setattr(weixin, "_api_post", post)

    await weixin._get_upload_url(None, **_upload_url_kwargs(), context_token="CTX")

    assert post.await_count == 1
    payload = post.await_args.kwargs["payload"]
    assert payload["context_token"] == "CTX"


@pytest.mark.asyncio
async def test_get_upload_url_omits_context_token_when_absent(monkeypatch):
    post = AsyncMock(return_value={"upload_param": "p"})
    monkeypatch.setattr(weixin, "_api_post", post)

    await weixin._get_upload_url(None, **_upload_url_kwargs())

    payload = post.await_args.kwargs["payload"]
    assert "context_token" not in payload