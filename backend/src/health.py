from __future__ import annotations
import asyncio
import time
import httpx
from .config import get_settings
from .state import CB_STATE, HEALTH_STATE, HEALTH_META, MODEL_REGISTRY, register_model_endpoint, registry_urls
from prometheus_client import Gauge


def static_upstreams(settings) -> dict[str, tuple[str, str]]:
    """Configured discovery targets, in preference order for duplicate model IDs."""
    return {
        **{url: ("generate", "vllm") for url in settings.gen_urls()},
        **{url: ("generate", "llamacpp") for url in settings.llamacpp_gen_urls()},
        **{url: ("embed", "vllm") for url in settings.emb_urls()},
    }


def _sync_discovery(pools: dict[str, tuple[str, str]], ttl: float) -> None:
    """Select one route per advertised name, preferring a healthy replica."""
    now = time.time()
    routes: dict[str, str] = {}
    healthy = set()
    for url in pools:
        health = HEALTH_STATE.get(url, {})
        if health.get("ok") and now - health.get("ts", 0) <= ttl:
            healthy.add(url)
        meta = HEALTH_META.get(url, {})
        for name in meta.get("models", []):
            if name not in routes or (url in healthy and routes[name] not in healthy):
                routes[name] = url

    for name, entry in list(MODEL_REGISTRY.items()):
        if entry.get("source") == "discovered" and name not in routes:
            del MODEL_REGISTRY[name]
    for name, url in routes.items():
        task, engine = pools[url]
        engine = HEALTH_META[url].get("engines", {}).get(name, engine)
        register_model_endpoint(name, url, task, engine_type=engine, source="discovered")


async def probe_upstream(http_client: httpx.AsyncClient, base: str, settings) -> dict:
    """Probe one upstream's health path and update HEALTH_STATE / HEALTH_META / CB_STATE.
    Used by the background poller and by the on-demand refresh endpoint."""
    start = time.time()
    status_code: int | None = None
    last_error = ""
    try:
        resp = await http_client.get(
            f"{base.rstrip('/')}{settings.HEALTH_CHECK_PATH}",
            timeout=httpx.Timeout(connect=2.0, read=3.0, write=3.0, pool=5.0),
        )
        status_code = int(resp.status_code)
        ok = 200 <= resp.status_code < 300
        if not ok:
            last_error = f"HTTP {status_code}"
    except Exception as e:
        ok = False
        last_error = e.__class__.__name__
    elapsed_ms = int((time.time() - start) * 1000)
    now_ts = time.time()
    meta = HEALTH_META.setdefault(base, {"history": []})
    pools = static_upstreams(settings)
    if ok:
        meta["last_ok_ts"] = now_ts
        meta["consecutive_fails"] = 0
        meta.pop("last_error", None)
        # Only configured static pools advertise routes. A managed container can
        # report aliases (including paths), or finish a probe after it was stopped.
        last_models_ts = float(meta.get("_models_ts", 0.0) or 0.0)
        if base in pools and (not meta.get("models") or not last_models_ts or now_ts - last_models_ts > 60.0):
            if not last_models_ts:
                # After an outage the old inventory no longer identifies this
                # server. Only a successful discovery can republish it.
                meta.pop("models", None)
            try:
                headers = {}
                if settings.INTERNAL_VLLM_API_KEY:
                    headers["Authorization"] = f"Bearer {settings.INTERNAL_VLLM_API_KEY}"
                r = await http_client.get(f"{base.rstrip('/')}/v1/models", headers=headers,
                                          timeout=httpx.Timeout(connect=2.0, read=4.0, write=3.0, pool=5.0))
                if 200 <= r.status_code < 300:
                    models = r.json().get("data")
                    if isinstance(models, list):
                        ids = [m["id"] for m in models if isinstance(m, dict)
                               and isinstance(m.get("id"), str) and m["id"].strip()]
                        meta["models"] = list(dict.fromkeys(ids))
                        # llama-server advertises its owner even on a shared OpenAI
                        # pool (notably the embedding pool, which has no engine flag).
                        meta["engines"] = {
                            m["id"]: "llamacpp" for m in models
                            if isinstance(m, dict) and m.get("owned_by") == "llamacpp"
                            and isinstance(m.get("id"), str)
                        }
                        meta["category"] = pools[base][0]
                        meta["_models_ts"] = now_ts
            except Exception:
                pass
    else:
        meta.pop("_models_ts", None)  # Recheck aliases immediately after a restart.
        meta["last_fail_ts"] = now_ts
        meta["consecutive_fails"] = int(meta.get("consecutive_fails", 0)) + 1
        meta["last_error"] = last_error or "error"
    HEALTH_STATE[base] = {"ok": ok, "ts": now_ts}
    if base in pools:
        _sync_discovery(pools, settings.HEALTH_CHECK_TTL_SEC)
    meta["last_status_code"] = status_code
    meta["last_latency_ms"] = elapsed_ms
    hist = meta.get("history", [])
    hist.append({"ts": now_ts, "ok": ok, "latency_ms": elapsed_ms, "status_code": status_code})
    meta["history"] = hist[-50:]
    try:
        UPSTREAM_HEALTH.labels(base_url=base).set(1 if ok else 0)
    except Exception:
        pass
    st = CB_STATE.setdefault(base, {"fail": 0, "open_until": 0.0})
    if not ok:
        st["fail"] = int(st.get("fail", 0)) + 1
        if st["fail"] >= settings.CB_FAILURE_THRESHOLD:
            st["open_until"] = time.time() + settings.CB_COOLDOWN_SEC
    else:
        st["fail"] = 0
        st["open_until"] = 0.0
    return {"url": base, "ok": ok, "status_code": status_code, "latency_ms": elapsed_ms, "error": last_error or None}


def all_upstream_urls(settings) -> list[str]:
    return sorted(set(static_upstreams(settings)).union(registry_urls()))


async def poll_upstreams_periodically(http_client: httpx.AsyncClient) -> None:
    """Background health poller for static upstream pools and managed model URLs."""
    while True:
        settings = get_settings()
        try:
            # One slow/dead engine must not expire an unrelated healthy model.
            await asyncio.gather(*(probe_upstream(http_client, base, settings)
                                   for base in all_upstream_urls(settings)), return_exceptions=True)
        except asyncio.CancelledError:
            break
        except Exception:
            # Never crash the poller
            pass
        try:
            await asyncio.sleep(max(1, int(settings.HEALTH_POLL_SEC)))
        except asyncio.CancelledError:
            break

# Prometheus gauge for upstream health (1=up, 0=down)
UPSTREAM_HEALTH = Gauge("gateway_upstream_health", "Upstream health status (1 up, 0 down)", ["base_url"])


