"""Gateway stream resources are returned even if no event reaches the client."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from src.routes import openai


class EngineStream(httpx.AsyncByteStream):
    def __init__(self, broken=False):
        self.closed = 0
        self.broken = broken

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        if self.broken:
            raise httpx.ReadError("interrupted")
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["connect", "timeout", "rejected", "cancel", "broken", "disconnect", "ok"])
async def test_stream_slot_lifetime(monkeypatch, failure):
    stream = EngineStream(broken=failure == "broken")

    def respond(request):
        if failure == "connect":
            raise httpx.ConnectError("offline")
        if failure == "timeout":
            raise httpx.ReadTimeout("deadline")
        if failure == "cancel":
            raise asyncio.CancelledError
        if failure == "rejected":
            return httpx.Response(422, json={"error": "bad input"})
        return httpx.Response(200, stream=stream)

    slot = object()
    acquire, release = AsyncMock(return_value=slot), AsyncMock()
    monkeypatch.setattr(openai, "acquire_stream_slot", acquire)
    monkeypatch.setattr(openai, "release_stream_slot", release)
    monkeypatch.setattr(openai, "record_usage", AsyncMock())
    monkeypatch.setattr(openai, "_CB_STATE", {})
    request = AsyncMock()
    request.headers = {}
    request.client.host = "local"
    request.json.return_value = {"stream": True, "model": "tiny", "max_tokens": None}

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(openai, "_get_http_client", lambda: client)
        call = openai.forward_json(request, "http://engine", "/v1/chat/completions", "", None)
        if failure in ("connect", "timeout"):
            with pytest.raises(HTTPException) as error:
                await call
            assert error.value.status_code == (504 if failure == "timeout" else 502)
        elif failure == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await call
        elif failure == "rejected":
            assert (await call).status_code == 422
        else:
            response = await call
            release.assert_not_awaited()
            send = AsyncMock()
            if failure == "disconnect":
                send.side_effect = OSError("client left")
            delivery = response({"type": "http", "asgi": {"spec_version": "2.4"}}, AsyncMock(), send)
            if failure == "broken":
                with pytest.raises(httpx.ReadError):
                    await delivery
            elif failure == "disconnect":
                from starlette.requests import ClientDisconnect
                with pytest.raises(ClientDisconnect):
                    await delivery
            else:
                await delivery
            assert stream.closed == 1
    acquire.assert_awaited_once_with("local")
    release.assert_awaited_once_with(slot)
