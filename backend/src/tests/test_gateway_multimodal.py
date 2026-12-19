"""Gateway timeout metadata and audio forwarding, without a live engine or database."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI

from src.auth import require_api_key
from src.models import Model
from src.routes import openai
from src.services import model_supervisor as ms
from src.state import MODEL_REGISTRY, get_model_registry, register_model_endpoint, set_model_registry


@pytest.fixture(autouse=True)
def isolated_registry():
    previous = get_model_registry()
    MODEL_REGISTRY.clear()
    yield
    MODEL_REGISTRY.clear()
    MODEL_REGISTRY.update(previous)


def register(**kwargs):
    register_model_endpoint("speech", "http://engine:8000", "generate", authoritative=True, **kwargs)


def test_timeout_metadata_survives_persistence_and_health_discovery():
    register(request_timeout_sec=1200, stream_timeout_sec=1800)
    saved = json.loads(json.dumps(get_model_registry()))
    MODEL_REGISTRY.clear()
    set_model_registry(saved)
    register_model_endpoint("speech", "http://rediscovered:8000", "generate", authoritative=False)
    assert MODEL_REGISTRY["speech"]["url"] == "http://rediscovered:8000"
    assert openai.get_timeout_for_request("speech", 512, False).read == 1200
    assert openai.get_timeout_for_request("speech", 512, True).read == 1800


def test_authoritative_registration_can_clear_previously_configured_timeouts():
    register(request_timeout_sec=1200, stream_timeout_sec=1800)
    register()
    assert openai.get_timeout_for_request("speech", 1000, False).read == 65
    assert openai.get_timeout_for_request("speech", 1000, True).read == 70


@pytest.mark.parametrize("stream,expected", [(False, 1200), (True, 1800)])
def test_direct_timeout_fields_take_precedence_over_legacy_request_defaults(stream, expected):
    register(request_timeout_sec=1200, stream_timeout_sec=1800,
             request_defaults_json=json.dumps({"request_timeout_sec": 90, "stream_timeout_sec": 120}))
    timeout = openai.get_timeout_for_request("speech", 512, stream)
    assert timeout.read == expected
    assert (timeout.connect, timeout.write, timeout.pool) == (5, 10, 5)


@pytest.mark.parametrize("stream,expected", [(False, 90), (True, 120)])
def test_legacy_timeout_defaults_remain_supported(stream, expected):
    register(request_defaults_json=json.dumps({"request_timeout_sec": 90, "stream_timeout_sec": 120}))
    assert openai.get_timeout_for_request("speech", 512, stream).read == expected


@pytest.mark.parametrize("invalid", [None, 0, -1, 0.5, True, "1200", float("inf"), float("nan"), 10 ** 1000])
@pytest.mark.parametrize("stream", [False, True])
def test_invalid_timeout_metadata_uses_existing_bounded_estimate(invalid, stream):
    register(request_timeout_sec=invalid, stream_timeout_sec=invalid)
    assert openai.get_timeout_for_request("speech", 0, stream).read == 30
    assert openai.get_timeout_for_request("speech", 100_000, stream).read == 300


@pytest.mark.parametrize("invalid", [0, -1, True, "1200", float("inf"), float("nan")])
def test_invalid_legacy_timeout_is_ignored(invalid):
    register(request_defaults_json=json.dumps({"request_timeout_sec": invalid}))
    assert openai.get_timeout_for_request("speech", 1000, False).read == 65


@pytest.mark.asyncio
async def test_supervisor_registers_model_timeout_columns(monkeypatch):
    sup = ms.ModelSupervisor()
    async def model_url(_):
        return "http://engine:8000"
    async def persisted():
        return True
    monkeypatch.setattr(sup, "model_url", model_url)
    monkeypatch.setattr(ms, "persist_model_registry", persisted)
    model = Model(served_model_name="speech", task="generate", engine_type="vllm",
                  request_timeout_sec=1200, stream_timeout_sec=1800)
    await sup._register(model)
    assert MODEL_REGISTRY["speech"]["request_timeout_sec"] == 1200
    assert MODEL_REGISTRY["speech"]["stream_timeout_sec"] == 1800


def gateway(monkeypatch, client):
    app = FastAPI()
    app.include_router(openai.router, prefix="/v1")
    app.dependency_overrides[require_api_key] = lambda: {"scopes": {"*"}}
    monkeypatch.setattr(openai, "_get_http_client", lambda: client)
    async def record_usage(*args, **kwargs):
        return None
    monkeypatch.setattr(openai, "record_usage", record_usage)
    return app


def audio_payload(stream=False):
    return {
        "model": "speech", "stream": stream, "max_tokens": 1024,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "Transcribe and identify speakers."},
            {"type": "audio_url", "audio_url": {"url": "data:audio/wav;base64,UklGRg=="}},
        ]}],
        "mm_processor_kwargs": {"language": "en", "diarize": True},
        "ctc_timestamps": True,
        # Client extras may not override the gateway's configured timeout or leak upstream.
        "request_timeout_sec": 1, "stream_timeout_sec": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("client_timeout_extras", [False, True])
async def test_audio_extensions_and_ctc_response_survive_gateway(monkeypatch, client_timeout_extras):
    captured = []
    expected = {
        "id": "audio-result", "object": "chat.completion", "model": "speech",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Fuel is ready."},
                     "finish_reason": "stop"}],
        "ctc_timestamps": [{"start": 0.2, "end": 1.4, "speaker": "speaker_0", "text": "Fuel is ready."}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
    }
    def respond(request):
        captured.append((json.loads(request.content), request.extensions["timeout"]))
        return httpx.Response(200, json=expected)
    register(request_timeout_sec=1200, stream_timeout_sec=1800,
             request_defaults_json=json.dumps({"temperature": 0, "request_timeout_sec": 90, "stream_timeout_sec": 120}))
    payload = audio_payload()
    if not client_timeout_extras:
        payload.pop("request_timeout_sec")
        payload.pop("stream_timeout_sec")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
        app = gateway(monkeypatch, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            response = await client.post("/v1/chat/completions", json=payload)
    assert response.status_code == 200
    assert response.json() == expected
    sent, timeout = captured[0]
    assert sent["messages"] == payload["messages"]
    assert sent["mm_processor_kwargs"] == payload["mm_processor_kwargs"]
    assert sent["ctc_timestamps"] is True
    assert sent["temperature"] == 0
    assert "request_timeout_sec" not in sent and "stream_timeout_sec" not in sent
    assert timeout["read"] == 1200


class EventStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"Fuel is ready."}}],"ctc_timestamps":[{"start":0.2}]}\n\n'
        yield b'data: [DONE]\n\n'


@pytest.mark.asyncio
async def test_audio_stream_uses_stream_timeout_without_leaking_gateway_controls(monkeypatch):
    captured = []
    def respond(request):
        captured.append((json.loads(request.content), request.extensions["timeout"]))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=EventStream())
    async def acquire(_):
        return True
    async def release(_):
        return None
    monkeypatch.setattr(openai, "acquire_stream_slot", acquire)
    monkeypatch.setattr(openai, "release_stream_slot", release)
    register(request_timeout_sec=1200, stream_timeout_sec=1800)
    payload = audio_payload(stream=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
        app = gateway(monkeypatch, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            response = await client.post("/v1/chat/completions", json=payload)
    assert response.status_code == 200
    assert '"ctc_timestamps":[{"start":0.2}]' in response.text
    assert "data: [DONE]" in response.text
    sent, timeout = captured[0]
    assert sent["messages"] == payload["messages"]
    assert sent["mm_processor_kwargs"] == payload["mm_processor_kwargs"]
    assert sent["ctc_timestamps"] is True
    assert "request_timeout_sec" not in sent and "stream_timeout_sec" not in sent
    assert timeout["read"] == 1800


@pytest.mark.asyncio
@pytest.mark.parametrize("nontext_part", [
    {"type": "audio_url", "audio_url": {"url": "data:audio/wav;base64,UklGRg=="}},
    {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
    {"type": "image_url", "image_url": {"url": "https://example.test/image.png"}},
])
async def test_chat_template_error_never_retries_multimodal_request_as_text(monkeypatch, nontext_part):
    captured = []
    error = {"error": {"message": "A chat template is required for this model.", "type": "BadRequestError"}}
    def respond(request):
        captured.append(request.url.path)
        if request.url.path.endswith("/completions") and not request.url.path.endswith("/chat/completions"):
            pytest.fail("Multimodal content must never fall back to plain completions")
        return httpx.Response(400, json=error)
    register()
    payload = audio_payload()
    payload["messages"][0]["content"][1] = nontext_part
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
        app = gateway(monkeypatch, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            response = await client.post("/v1/chat/completions", json=payload)
    assert response.status_code == 400
    assert response.json() == error
    assert captured == ["/v1/chat/completions"]


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["Hello", [{"type": "text", "text": "Hello"}]])
async def test_chat_template_error_keeps_existing_text_only_fallback(monkeypatch, content):
    captured = []
    def respond(request):
        captured.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(400, json={"error": {"message": "A chat template is required."}})
        return httpx.Response(200, json={"id": "fallback", "model": "speech",
                                       "choices": [{"index": 0, "text": "Hello there.", "finish_reason": "stop"}]})
    register()
    payload = {"model": "speech", "messages": [{"role": "user", "content": content}], "max_tokens": 64}
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as upstream:
        app = gateway(monkeypatch, upstream)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway") as client:
            response = await client.post("/v1/chat/completions", json=payload)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Hello there."
    assert [path for path, _ in captured] == ["/v1/chat/completions", "/v1/completions"]
    assert captured[1][1]["prompt"] == "User: Hello\n\nAssistant:"
