"""No network or Docker daemon required."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import docker
import pytest
from fastapi import HTTPException

from src.routes import models
from src.services import bundles


@pytest.fixture
def settings(tmp_path, monkeypatch):
    config = bundles.get_settings().model_copy(update={
        "OFFLINE_MODE": True, "REQUIRE_IMAGE_PRECACHE": False,
        "CORTEX_EXPORT_DIR": str(tmp_path), "CORTEX_TRANSFER_DIRS": str(tmp_path),
    })
    monkeypatch.setattr(bundles, "get_settings", lambda: config)
    monkeypatch.setattr(models, "get_settings", lambda: config)
    return config


async def test_offline_lookup_is_local_only(settings, monkeypatch):
    fetch = AsyncMock()
    monkeypatch.setattr(models, "fetch_hf_config", fetch)
    with pytest.raises(HTTPException) as exc:
        await models.hf_config("fixture/sample")
    assert exc.value.status_code == 409
    fetch.assert_not_called()


@pytest.mark.parametrize("offline,precache,allowed", [
    (True, False, False), (False, True, False), (False, False, True),
])
async def test_transfer_respects_gateway_policy(settings, monkeypatch, offline, precache, allowed):
    settings.OFFLINE_MODE = offline
    settings.REQUIRE_IMAGE_PRECACHE = precache
    monkeypatch.setattr(bundles, "image_info", lambda ref: None)
    req = bundles.ExportRequest(destination=settings.CORTEX_EXPORT_DIR,
                                image_refs=["example:1", "redis:cortex-1", "prom/prometheus:cortex-test"])
    plan = await bundles.plan_export(req)
    assert plan["pull_missing"] is allowed
    assert plan["missing_images"] == ["example:1"]
    assert plan["unbuilt_images"] == ["redis:cortex-1", "prom/prometheus:cortex-test"]
    req.pull_missing = False
    assert not (await bundles.plan_export(req))["pull_missing"]


@pytest.mark.parametrize("ref", ["example:1", "redis:cortex-test", "prom/prometheus:cortex-test"])
def test_no_pull_on_cache_miss(settings, monkeypatch, tmp_path, ref):
    client = Mock()
    client.images.get.side_effect = docker.errors.ImageNotFound("missing")
    monkeypatch.setattr(bundles, "_cli", lambda: client)
    settings.OFFLINE_MODE = ref == "example:1"
    with pytest.raises(bundles.BundleError):
        bundles._save_image(ref, str(tmp_path / "image.tar"), Mock(), True)
    client.images.pull.assert_not_called()
    assert not list(tmp_path.iterdir())


async def test_missing_docker_is_distinct_from_empty_cache(settings, monkeypatch):
    db = AsyncMock()
    db.__aenter__.return_value = db
    db.execute.return_value = SimpleNamespace(all=lambda: [])
    monkeypatch.setattr(bundles, "_session_factory", lambda: lambda: db)
    monkeypatch.setattr(bundles.docker, "from_env", Mock(side_effect=docker.errors.DockerException("offline")))
    assert await bundles.list_images() == {"docker_available": False, "pull_allowed": False, "images": []}
    with pytest.raises(bundles.BundleError, match="Docker is unavailable"):
        await bundles.plan_export(bundles.ExportRequest(destination=settings.CORTEX_EXPORT_DIR, image_refs=["example:1"]))
