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


def test_memory_budget_applies_only_to_tmpfs(tmp_path):
    import os
    dev = tmp_path.stat().st_dev
    identity = f"{os.major(dev)}:{os.minor(dev)}"
    mounts = tmp_path / "mountinfo"
    (tmp_path / "memory.current").write_text("130")
    (tmp_path / "memory.max").write_text("400")

    def headroom():
        return bundles._tmpfs_headroom(str(tmp_path), mountinfo=mounts, cgroup=tmp_path)

    mounts.write_text(f"20 1 {identity} /transfer /exports rw - ext4 drive rw\n")
    assert headroom() is None
    mounts.write_text(f"20 1 {identity} /transfer /exports rw - tmpfs tmpfs rw\n")
    assert headroom() == 270
    (tmp_path / "memory.max").write_text("max")
    assert headroom() is None


async def test_oversize_memory_export_rejected_before_writing(settings, monkeypatch):
    monkeypatch.setattr(bundles, "_tmpfs_headroom", lambda _: 100)
    monkeypatch.setattr(bundles, "image_info", lambda _: {"size_bytes": 128})
    request = bundles.ExportRequest(destination=settings.CORTEX_EXPORT_DIR, image_refs=["fixture:1"])
    plan = await bundles.plan_export(request)
    assert not plan["sufficient"] and plan["free_bytes"] == 100
    with pytest.raises(bundles.BundleError, match="disk-backed"):
        await bundles.start_export(request)
