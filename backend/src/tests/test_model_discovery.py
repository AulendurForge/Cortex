"""Registry, supervisor and playground regressions with no database, Docker or network."""
from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from src import health, state
from src.config import get_settings
from src.routes import chat
from src.services import model_supervisor as ms
from src.services.registry_persistence import persist_model_registry, restore_model_registry


@pytest.fixture(autouse=True)
def pools(monkeypatch):
    snapshots = [(table, table.copy()) for table in
                 (state.MODEL_REGISTRY, state.HEALTH_STATE, state.HEALTH_META, state.CB_STATE)]
    for table, _ in snapshots:
        table.clear()
    settings = SimpleNamespace(
        gen_urls=lambda: ["http://gen"], emb_urls=lambda: ["http://emb"],
        llamacpp_gen_urls=lambda: ["http://cpp"], HEALTH_CHECK_TTL_SEC=30,
        HEALTH_CHECK_PATH="/health", INTERNAL_VLLM_API_KEY="",
        CB_FAILURE_THRESHOLD=3, CB_COOLDOWN_SEC=30,
    )
    monkeypatch.setattr(chat, "get_settings", lambda: settings)
    monkeypatch.setattr(chat, "_get_session", lambda: None)
    monkeypatch.setattr(health, "UPSTREAM_HEALTH", Mock())
    yield settings
    for table, saved in snapshots:
        table.clear()
        table.update(saved)


def model(name, status="running", task="generate", archived=False):
    return SimpleNamespace(id=7, served_model_name=name, state=status, archived=archived,
                           task=task, engine_type="llamacpp", request_timeout_sec=600)


def fake_session(*results):
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.execute.side_effect = results
    return session


async def discover(settings, base, *names, status=200):
    client = AsyncMock()
    client.get.side_effect = [httpx.Response(status), httpx.Response(200, json={
        "data": [{"id": name} for name in names]
    })]
    state.HEALTH_META.setdefault(base, {}).pop("_models_ts", None)
    await health.probe_upstream(client, base, settings)
    return client


async def test_running_api_reserves_managed_names_and_filters_tasks(monkeypatch, pools):
    rows = [model(s, s) for s in ("stopped", "failed", "starting", "loading", "stopping")]
    rows += [model("archived", archived=True), model("embed", task=" Embeddings "),
             model("rank", task="rerank"), model("Local"), model("Local"), model("no-poll")]
    result = Mock()
    result.all.return_value = rows
    session = fake_session(result, result)
    monkeypatch.setattr(chat, "_get_session", lambda: lambda: session)
    await discover(pools, "http://gen", "external", *(m.served_model_name for m in rows[:-1]))
    await discover(pools, "http://emb", "vectors")
    app = FastAPI()
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[chat.require_user_session] = lambda: {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/models/running")
        assert response.status_code == 200
        assert [m["served_model_name"] for m in response.json()] == ["external", "Local", "no-poll"]
        assert response.json()[1] == dict(served_model_name="Local", engine_type="llamacpp",
                                          task="generate", state="running")
        all_models = await client.get("/v1/models/running?include_embed=true")
        assert [m["served_model_name"] for m in all_models.json()] == [
            "embed", "external", "Local", "no-poll", "vectors"
        ]


async def test_static_inventory_refresh_failover_and_health_expiry(pools):
    assert health.all_upstream_urls(pools) == ["http://cpp", "http://emb", "http://gen"]
    await discover(pools, "http://cpp", "a", "a", "repo/name")
    await discover(pools, "http://gen", "a")
    assert state.MODEL_REGISTRY["a"]["url"] == "http://gen"
    await discover(pools, "http://gen", status=404)
    assert state.MODEL_REGISTRY["a"]["url"] == "http://cpp"
    assert state.MODEL_REGISTRY["a"]["engine_type"] == "llamacpp"
    await discover(pools, "http://cpp", "repo/name")
    assert [m.served_model_name for m in await chat._running_models()] == ["repo/name"]
    state.HEALTH_STATE["http://cpp"]["ts"] = time.time() - 31
    assert await chat._running_models() == []
    await discover(pools, "http://cpp")
    assert "repo/name" not in state.MODEL_REGISTRY


async def test_recovery_needs_a_new_inventory_before_republishing_old_names(pools):
    await discover(pools, "http://gen", "previous")
    client = AsyncMock()
    client.get.side_effect = [httpx.Response(503), httpx.Response(200), httpx.Response(500)]
    await health.probe_upstream(client, "http://gen", pools)
    await health.probe_upstream(client, "http://gen", pools)
    assert await chat._running_models() == []


async def test_recovered_pool_refreshes_before_cache_timeout_and_supports_slashes(monkeypatch, pools):
    await discover(pools, "http://cpp", "old")
    client = AsyncMock()
    client.get.side_effect = [httpx.Response(503), httpx.Response(200),
                              httpx.Response(200, json={"data": [{"id": "org/new"}]})]
    await health.probe_upstream(client, "http://cpp", pools)
    assert await chat._running_models() == []
    await health.probe_upstream(client, "http://cpp", pools)
    assert set(state.MODEL_REGISTRY) == {"org/new"}

    rows, lookup = Mock(), Mock()
    rows.all.return_value = []
    lookup.scalar_one_or_none.return_value = None
    session = fake_session(rows, lookup)
    monkeypatch.setattr(chat, "_get_session", lambda: lambda: session)
    app = FastAPI()
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[chat.require_user_session] = lambda: {}
    app.dependency_overrides[get_settings] = lambda: pools
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/models/org%2Fnew/constraints")
        assert response.status_code == 200
        assert response.json()["served_model_name"] == "org/new"


async def test_managed_probe_does_not_create_aliases_or_move_route(monkeypatch, pools):
    sup = ms.ModelSupervisor()
    m = model("local")
    monkeypatch.setattr(sup, "model_url", AsyncMock(return_value="http://managed"))
    await sup._register(m)
    client = await discover(pools, "http://managed", "alias")
    assert client.get.await_count == 1
    await discover(pools, "http://gen", "local")
    assert set(state.MODEL_REGISTRY) == {"local"}
    entry = state.MODEL_REGISTRY["local"]
    assert (entry["url"], entry["engine_type"], entry["request_timeout_sec"]) == ("http://managed", "llamacpp", 600)
    assert await chat._running_models() == []  # no managed DB row
    await sup._unregister(m)
    await discover(pools, "http://managed", "alias", "local")
    assert state.MODEL_REGISTRY == {}


async def test_restart_discards_transient_routes_and_preserves_manual(pools):
    row = SimpleNamespace(value=json.dumps({
        "stopped": {"url": "http://old"}, "alias": {"url": "http://old"},
        "deleted": {"url": "http://gone", "source": "managed"},
        "orphan": {"url": "http://llamacpp-model-5:8000"},
        "old-static": {"url": "http://gen"},
        "removed-pool": {"url": "http://removed", "source": "discovered"},
        "manual": {"url": "http://other", "engine_type": "llamacpp", "request_timeout_sec": 123},
    }))
    config, names = Mock(), Mock()
    config.scalar_one_or_none.return_value = row
    names.scalars.return_value.all.return_value = ["stopped"]
    session = fake_session(config, names)
    await restore_model_registry(lambda: session, set(health.static_upstreams(pools)))
    assert set(json.loads(row.value)) == set(state.MODEL_REGISTRY) == {"manual"}
    session.commit.assert_awaited_once()
    assert state.MODEL_REGISTRY["manual"]["request_timeout_sec"] == 123
    await discover(pools, "http://gen", "manual")
    assert await chat._running_models() == []
    await discover(pools, "http://other")
    assert (await chat._running_models())[0].engine_type == "llamacpp"


async def test_persistence_writes_only_manual_routes(monkeypatch, pools):
    from src import main

    row = SimpleNamespace(value="{}")
    config = Mock()
    config.scalar_one_or_none.return_value = row
    session = fake_session(config)
    monkeypatch.setattr(main, "SessionLocal", lambda: session)
    state.register_model_endpoint("manual", "http://other", "generate", source="manual")
    state.register_model_endpoint("local", "http://managed", "generate", source="managed")
    await discover(pools, "http://gen", "static")
    assert await persist_model_registry()
    assert json.loads(row.value) == {"manual": state.MODEL_REGISTRY["manual"]}


@pytest.mark.parametrize("fail_stop", [False, True])
async def test_late_recovery_repairs_registry_and_stop_retires_route(monkeypatch, fail_stop):
    m = model("managed")
    sup = ms.ModelSupervisor()
    monkeypatch.setattr(sup, "model_url", AsyncMock(return_value="http://managed"))
    monkeypatch.setattr(sup, "probe", AsyncMock(side_effect=[ms.Probe("loading"), ms.Probe("ready")]))
    monkeypatch.setattr(ms.dm, "container_status", lambda m: "running")
    monkeypatch.setattr(sup, "_get", AsyncMock(return_value=m))
    monkeypatch.setattr(sup, "_set_state", AsyncMock())
    monkeypatch.setattr(sup, "_session_factory", lambda: fake_session)
    await sup._reconcile_model(m, startup=True)
    assert not state.MODEL_REGISTRY
    await sup._reconcile_model(m, startup=False)
    assert state.MODEL_REGISTRY["managed"]["url"] == "http://managed"
    assert state.HEALTH_STATE["http://managed"]["ok"]

    def stop(_):
        assert "managed" not in state.MODEL_REGISTRY
        if fail_stop:
            raise RuntimeError("stop failed")

    monkeypatch.setattr(ms.dm, "stop_container_for_model", stop)
    if fail_stop:
        with pytest.raises(ms.SupervisorError):
            await sup.stop(m.id)
    else:
        await sup.stop(m.id)
    assert not state.MODEL_REGISTRY
    assert "http://managed" not in state.HEALTH_STATE


async def test_rediscover_after_empty_startup_and_rapid_restart(pools):
    base = "http://emb"
    client = AsyncMock()
    def inventory(*names):
        return httpx.Response(200, json={"data": [{"id": name, "owned_by": "llamacpp"} for name in names]})
    client.get.side_effect = [
        httpx.Response(200), inventory(), httpx.Response(200), inventory("first"),
        httpx.Response(503), httpx.Response(200), inventory("second"),
    ]
    for _ in range(2):
        await health.probe_upstream(client, base, pools)
    assert state.MODEL_REGISTRY["first"]["engine_type"] == "llamacpp"
    assert await chat._running_models() == []
    await health.probe_upstream(client, base, pools)
    assert await chat._running_models(include_embed=True) == []
    await health.probe_upstream(client, base, pools)
    assert list(state.MODEL_REGISTRY) == ["second"]
    assert state.MODEL_REGISTRY["second"]["task"] == "embed"
