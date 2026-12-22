"""Exercise real, already-running offline engines without the Docker socket.

Set CORTEX_TEST_ISOLATED=1, CORTEX_TEST_ADMIN_PASS and both CORTEX_TEST_<ENGINE>_<TASK>
variables per engine (VLLM or LLAMACPP, CHAT or EMBED). See isolated-validation.md.
"""
from __future__ import annotations

import json
import math
import os
from urllib.parse import quote
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.live


@pytest.fixture(scope="module")
def admin():
    if os.getenv("CORTEX_TEST_ISOLATED") != "1":
        pytest.skip("requires a disposable offline Cortex instance")
    url = httpx.URL(os.environ["CORTEX_GATEWAY_URL"])
    assert url.host in ("127.0.0.1", "::1", "localhost")
    with httpx.Client(base_url=url, timeout=90, trust_env=False) as client:
        client.post("/auth/login", json={
            "username": os.getenv("CORTEX_TEST_ADMIN_USER", "admin"),
            "password": os.environ["CORTEX_TEST_ADMIN_PASS"],
        }).raise_for_status()
        yield client
        client.post("/auth/logout").raise_for_status()


@pytest.fixture(scope="module")
def api(admin):
    key = admin.post("/admin/keys", json={"scopes": "chat,embeddings"}).raise_for_status().json()
    try:
        with httpx.Client(base_url=admin.base_url, trust_env=False, timeout=90,
                          headers={"Authorization": "Bearer " + key["token"]}) as client:
            yield client
    finally:
        admin.delete(f"/admin/keys/{key['id']}").raise_for_status()


@pytest.fixture(scope="module", params=["llamacpp", "vllm"])
def pair(request, admin):
    prefix = f"CORTEX_TEST_{request.param.upper()}_"
    chat, embed = (os.getenv(prefix + task) for task in ("CHAT", "EMBED"))
    if not chat and not embed:
        pytest.skip(f"No local {request.param} pair configured")
    assert chat and embed and chat != embed, f"Configure {prefix}CHAT and {prefix}EMBED"
    return request.param, chat, embed


def test_playground_inventory(admin, pair):
    engine, chat, embed = pair
    choices = admin.get("/v1/models/running").raise_for_status().json()
    names = [item["served_model_name"] for item in choices]
    assert names.count(chat) == 1 and embed not in names
    inventory = admin.get("/v1/models/running?include_embed=true").raise_for_status().json()
    for name, task in ((chat, "generate"), (embed, "embed")):
        row, = [item for item in inventory if item["served_model_name"] == name]
        assert row["state"] == "running" and row["task"] == task and row["engine_type"] == engine
        details = admin.get(f"/v1/models/{quote(name, safe='')}/constraints").raise_for_status().json()
        assert details["served_model_name"] == name and details["engine_type"] == engine


@pytest.mark.parametrize("stream", [False, True])
def test_chat_and_usage(admin, api, pair, stream):
    _, chat, _ = pair
    payload = {"model": chat, "stream": stream, "temperature": 0, "max_tokens": 128,
               "messages": [{"role": "user", "content": "Reply only with the word ORBIT. /no_think"}]}
    if stream:
        payload["stream_options"] = {"include_usage": True}
        with admin.stream("POST", "/v1/chat/completions", json=payload) as response:
            response.raise_for_status()
            assert response.headers["content-type"].startswith("text/event-stream")
            events = [line[5:].strip() for line in response.iter_lines() if line.startswith("data:")]
        assert events[-1] == "[DONE]"
        chunks = [json.loads(event) for event in events[:-1]]
        assert not any(chunk.get("error") for chunk in chunks)
        text = "".join(choice.get("delta", {}).get("content") or "" for chunk in chunks
                       for choice in chunk.get("choices", []))
        usage = next(chunk["usage"] for chunk in chunks if chunk.get("usage"))
    else:
        data = api.post("/v1/chat/completions", json=payload).raise_for_status().json()
        assert data["model"] == chat
        text, usage = data["choices"][0]["message"]["content"], data["usage"]
    assert "ORBIT" in text.upper()
    assert usage["prompt_tokens"] > 0 and usage["completion_tokens"] > 0


def test_embedding_batch(api, pair):
    _, _, embed = pair
    payload = {"model": embed, "input": ["search_query: green apples", "search_query: a bright star"],
               "encoding_format": "float"}
    data = api.post("/v1/embeddings", json=payload).raise_for_status().json()
    assert data["model"] == embed and data["usage"]["prompt_tokens"] > 0
    assert [item["index"] for item in data["data"]] == [0, 1]
    a, b = (item["embedding"] for item in data["data"])
    assert len(a) == len(b) > 0 and a != b
    for vector in (a, b):
        assert all(math.isfinite(x) for x in vector) and any(vector)


def test_saved_chat_roundtrip(admin, pair):
    engine, chat, _ = pair
    path = "/v1/chat/sessions"
    row = admin.post(path, json={"model_name": chat}).raise_for_status().json()
    url = f"{path}/{row['id']}"
    try:
        assert row["engine_type"] == engine
        turns = [("user", f"offline {uuid4().hex}"), ("assistant", "A saved reply")]
        for role, content in turns:
            admin.post(url + "/messages", json={"role": role, "content": content}).raise_for_status()
        loaded = admin.get(url).raise_for_status().json()
        assert loaded["model_name"] == chat
        assert [(item["role"], item["content"]) for item in loaded["messages"]] == turns
    finally:
        admin.delete(url).raise_for_status()
    assert admin.get(url).status_code == 404
