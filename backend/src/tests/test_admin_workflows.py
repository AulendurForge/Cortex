"""Authenticated workflows for a fresh docker.compose.isolated.yaml stack.

Inside its gateway, use the environment from docs/operations/isolated-validation.md
and add -e CORTEX_TEST_ISOLATED=1 to the exec command. Run
python -m pytest -m integration src/tests/test_admin_workflows.py

Requires CORTEX_TEST_ADMIN_PASS. CORTEX_TEST_ADMIN_USER defaults to admin,
CORTEX_GATEWAY_URL to http://127.0.0.1:8084 and CORTEX_TEST_REQUEST_DELAY to
0.06 seconds. The gateway's own PostgreSQL configuration is used only to seed
and remove synthetic usage and remove test keys after API revocation. No engine,
Docker socket, mounted drives or existing data required.
"""
from __future__ import annotations

import asyncio
import csv
import io
import os
import time
from uuid import uuid4

import httpx
import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("CORTEX_TEST_ISOLATED") != "1",
        reason="requires CORTEX_TEST_ISOLATED=1 inside a disposable gateway",
    ),
]


def _client():
    url = httpx.URL(os.getenv("CORTEX_GATEWAY_URL", "http://127.0.0.1:8084"))
    if url.host not in {"127.0.0.1", "::1", "localhost"}:
        pytest.fail("admin workflow tests require a loopback gateway")
    delay = float(os.getenv("CORTEX_TEST_REQUEST_DELAY", "0.06"))
    return httpx.Client(base_url=url, timeout=30, trust_env=False,
                        event_hooks={"request": [lambda request: time.sleep(delay)]})


def _json(response, status=200):
    assert response.status_code == status, (response.request.method, response.request.url, response.status_code)
    return response.json()


def _get(client, path, **params):
    return _json(client.get("/admin/" + path, params=params))


@pytest.fixture(scope="module")
def admin():
    with _client() as client:
        username = os.getenv("CORTEX_TEST_ADMIN_USER", "admin")
        _json(client.post("/auth/login", json={"username": username, "password": os.environ["CORTEX_TEST_ADMIN_PASS"]}))
        assert _json(client.get("/auth/me")) == {"username": username, "role": "Admin"}
        yield client


async def _sql(statement, *args):
    import asyncpg
    from sqlalchemy.engine import make_url
    from src.config import get_settings

    url = make_url(get_settings().DATABASE_URL)
    port = os.getenv("CORTEX_TEST_ISOLATED_DB_PORT")
    local_db = url.host in {"127.0.0.1", "::1"} and port and url.port == int(port)
    if url.database != "cortex" or not (url.host == "postgres" or local_db):
        pytest.fail("expected postgres or explicitly configured disposable loopback database")
    conn = await asyncpg.connect(**url.translate_connect_args(username="user"))
    try:
        return await conn.execute(statement, *args)
    finally:
        await conn.close()


@pytest.fixture
def tag():
    return "workflow-" + uuid4().hex


@pytest.fixture
def create(admin, request):
    """Register cleanup as soon as a POST succeeds, even for unexpected successes."""
    def post(resource, *, client=None, status=200, **body):
        response = (client or admin).post("/admin/" + resource, json=body)
        if response.status_code == 200:
            row = response.json()
            kind = resource.split("/")[-1]
            path = f"/admin/{kind}/{row['id']}"

            def remove():
                result = admin.delete(path)
                if kind == "keys":
                    _json(result)
                    # DELETE only disables keys. Match both fields returned at issuance.
                    deleted = asyncio.run(_sql(
                        "DELETE FROM api_keys WHERE id=$1 AND prefix=$2 AND disabled",
                        row["id"], row["prefix"],
                    ))
                    assert deleted == "DELETE 1"
                else:
                    assert result.status_code in (200, 404), path

            request.addfinalizer(remove)
        return _json(response, status)
    return post


@pytest.fixture
def org(create, tag):
    return create("orgs", name=tag)


@pytest.fixture
def member(create, tag, org):
    password = uuid4().hex
    username = tag + "-a"
    user = create("users", username=username, password=password, role="user", org_id=org["id"])
    assert user == {"id": user["id"], "username": username, "role": "User", "status": "active", "org_id": org["id"]}
    return user, {"username": username, "password": password}


@pytest.fixture
def signed_in(member):
    user, login = member
    with _client() as client:
        identity = _json(client.post("/auth/login", json=login))["user"]
        assert identity == {"username": user["username"], "role": "User"}
        assert _json(client.get("/auth/me")) == identity
        yield client


def test_organization_rename_conflict_and_lookup(admin, create, tag, org):
    other = create("orgs", name=f"  {tag}-two  ")
    assert other["name"] == tag + "-two"
    path = f"/admin/orgs/{org['id']}"
    duplicate = create("orgs", name=tag, status=409)
    assert duplicate["error"]["message"] == "name_exists"
    conflict = _json(admin.patch(path, json={"name": other["name"]}), 409)
    assert conflict["error"]["message"] == "name_exists"
    assert _get(admin, "orgs", q=tag.upper(), limit=1, offset=1) == [org]
    assert _json(admin.patch(path, json={"name": tag})) == org
    renamed = _json(admin.patch(path, json={"name": tag + "-one"}))
    assert renamed == {**org, "name": tag + "-one"}
    lookup = _get(admin, "orgs/lookup", limit=1000)
    assert lookup.index(renamed) < lookup.index(other)
    assert _get(admin, "orgs", q=tag) == [other, renamed]


@pytest.mark.parametrize("name", ["   ", "x" * 129])
def test_invalid_org_names_leave_original_unchanged(admin, create, org, name):
    create("orgs", name=name, status=422)
    _json(admin.patch(f"/admin/orgs/{org['id']}", json={"name": name}), 422)
    assert _get(admin, "orgs", q=org["name"]) == [org]


def test_user_filters_update_and_unassign(admin, create, member, tag):
    user, login = member
    assert create("users", **login, status=409)["error"]["message"] == "username_exists"
    second = create("users", username=tag + "-b", password=uuid4().hex)
    assert _get(admin, "users", q=tag, sort="username:asc", offset=1, limit=1) == [second]
    assert _get(admin, "users", q=tag.upper(), org_id=user["org_id"], role="User", status="active") == [user]
    assert _get(admin, "users/lookup", q=tag) == [
        {"id": row["id"], "username": row["username"]} for row in (user, second)
    ]
    path = f"/admin/users/{user['id']}"
    for invalid in ({"role": "unknown"}, {"status": "unknown"}, {"password": "short"}):
        _json(admin.patch(path, json=invalid), 422)
    assert _json(admin.patch(path, json={"role": "USER"})) == user
    assert _json(admin.patch(path, json={"org_id": None})) == {**user, "org_id": None}
    assert _get(admin, "users", org_id=user["org_id"]) == []


def test_disable_reset_password_and_logout(admin, signed_in, member):
    user, login = member
    path = f"/admin/users/{user['id']}"
    disabled = _json(admin.patch(path, json={"status": "disabled"}))
    assert disabled == {**user, "status": "disabled"}
    assert _get(admin, "users", org_id=user["org_id"], status="disabled") == [disabled]
    _json(signed_in.get("/auth/me"), 401)
    _json(signed_in.get("/admin/me/keys"), 401)
    assert _json(signed_in.post("/auth/login", json=login), 403)["error"]["message"] == "account_disabled"

    new_login = {**login, "password": uuid4().hex}
    assert _json(admin.patch(path, json={"status": "active", "password": new_login["password"]})) == user
    with _client() as fresh:
        _json(fresh.post("/auth/login", json=login), 401)
        _json(fresh.post("/auth/login", json=new_login))
        assert _get(fresh, "me/keys") == []
        _json(fresh.post("/auth/logout"))
        _json(fresh.get("/auth/me"), 401)


def test_permissions_for_anonymous_and_regular_users(admin, create, signed_in, member):
    user, _ = member
    with _client() as anonymous:
        _json(anonymous.get("/admin/me/keys"), 401)
        for path in ("orgs", "users", "keys", "usage", "usage/export", "deployment/jobs", "bundles/status"):
            _json(anonymous.get("/admin/" + path), 401)
            _json(signed_in.get("/admin/" + path), 403)
    _json(signed_in.patch(f"/admin/users/{user['id']}", json={"org_id": None}), 403)
    create("keys", client=signed_in, user_id=user["id"], status=403)
    assert _get(admin, "users", org_id=user["org_id"]) == [user]


def test_stale_attribution_is_rejected(admin, create, member, tag):
    user, _ = member
    stale = create("orgs", name=tag + "-removed")
    _json(admin.delete(f"/admin/orgs/{stale['id']}"))
    bad_org = {"org_id": stale["id"]}
    create("users", username=tag + "-new", password=uuid4().hex, **bad_org, status=422)
    path = f"/admin/users/{user['id']}"
    _json(admin.patch(path, json={**bad_org, "status": "disabled"}), 422)
    assert _get(admin, "users", q=tag) == [user]
    create("keys", **bad_org, status=422)
    _json(admin.delete(path))
    create("keys", user_id=user["id"], status=422)
    _json(admin.patch(path, json={"status": "active"}), 404)


def test_key_ownership_listing_and_revocation(admin, create, member, signed_in, org, tag):
    user, _ = member
    other = create("users", username=tag + "-b", password=uuid4().hex, org_id=org["id"])
    foreign = create("keys", user_id=other["id"], org_id=org["id"])
    managed = create("keys", user_id=user["id"], org_id=org["id"], scopes="embeddings",
                     expires_at="2099-01-01T12:00:00+02:00")
    personal = create("me/keys", client=signed_in, scopes="completions")
    assert all(key["token"].startswith(key["prefix"]) for key in (foreign, managed, personal))

    mine = _get(signed_in, "me/keys")
    assert [row["id"] for row in mine] == [personal["id"], managed["id"]]
    assert all(row["user_id"] == user["id"] and row["org_id"] == org["id"] for row in mine)
    assert mine[0]["scopes"] == "completions"
    assert mine[1]["scopes"] == "embeddings"
    assert mine[1]["expires_at"].startswith("2099-01-01T10:00:00")
    _json(signed_in.delete(f"/admin/me/keys/{foreign['id']}"), 404)
    assert [row["id"] for row in _get(admin, "keys", user_id=other["id"])] == [foreign["id"]]

    filters = {"org_id": org["id"], "user_id": user["id"]}
    listed = _get(admin, "keys", **filters, sort="id:asc")
    assert [row["id"] for row in listed] == [managed["id"], personal["id"]]
    assert all(row["org_name"] == org["name"] and row["username"] == user["username"] for row in listed)
    assert all("hash" not in row and "token" not in row for row in mine + listed)
    assert _get(admin, "keys", **filters, q=personal["prefix"]) == [listed[1]]
    unnamed, = _get(admin, "keys", **filters, include_names=False, limit=1)
    assert unnamed["username"] is None and unnamed["org_name"] is None

    _json(signed_in.delete(f"/admin/me/keys/{personal['id']}"))
    assert _get(admin, "keys", **filters) == [listed[0]]
    _json(admin.delete(f"/admin/keys/{managed['id']}"))
    assert _get(signed_in, "me/keys") == []
    for rows in (_get(signed_in, "me/keys", include_disabled=True),
                 _get(admin, "keys", **filters, include_disabled=True)):
        assert [row["id"] for row in rows] == [personal["id"], managed["id"]]
        assert all(row["disabled"] for row in rows)


def test_key_validation_and_expiry(admin, create, signed_in, member):
    user, _ = member
    for resource, client in (("keys", admin), ("me/keys", signed_in)):
        create(resource, client=client, ip_allowlist="127.0.0.1,not-an-ip", status=422)
        create(resource, client=client, scopes="x" * 129, status=422)
    assert _get(signed_in, "me/keys", include_disabled=True) == []

    expired = create("me/keys", client=signed_in, expires_at="2000-01-01T00:00:00")
    revoked = create("keys", user_id=user["id"])
    _json(admin.delete(f"/admin/keys/{revoked['id']}"))
    # Exercise bearer authentication without a model or a dispatchable inference body.
    with _client() as client:
        for key, message in ((expired, "API key expired"), (revoked, "Invalid API key")):
            headers = {"Authorization": "Bearer " + key["token"]}
            response = client.post("/v1/embeddings", headers=headers, json={})
            assert _json(response, 401)["error"]["message"] == message


@pytest.fixture
def usage_rows(create, member, tag):
    user, _ = member
    key = create("keys", user_id=user["id"], org_id=user["org_id"])
    model = tag + ",model"  # CSV must quote this field.
    # Seed through the exact disposable identity created over HTTP. No inference required.
    try:
        inserted = asyncio.run(_sql("""
            INSERT INTO usage (model_name, key_id, user_id, org_id, task, req_id, status_code,
                               prompt_tokens, completion_tokens, total_tokens, latency_ms, created_at)
            SELECT $1, k.id, u.id, u.org_id, v.task, u.username || v.req, v.code, v.pt, v.ct, v.pt+v.ct,
                   v.latency, now() - v.age
            FROM api_keys k JOIN users u ON u.id = k.user_id
            CROSS JOIN (VALUES
                ('generate', 'a', 200, 3, 5, 10, interval '3 minutes'),
                ('generate', 'b', 201, 7, 2, 30, interval '2 minutes'),
                ('embed',    'c', 503, 0, 0, 90, interval '1 minute'),
                ('generate', 'd', 200, 9, 9, 80, interval '2 days')
            ) AS v(task, req, code, pt, ct, latency, age)
            WHERE k.id=$2 AND k.prefix=$3 AND u.username=$4 AND k.org_id=u.org_id
            ORDER BY v.age DESC
        """, model, key["id"], key["prefix"], user["username"]))
        assert inserted == "INSERT 0 4"
        yield {"model": model, "key_id": key["id"], "org_id": user["org_id"], "user_id": user["id"], "hours": 1}
    finally:
        asyncio.run(_sql("DELETE FROM usage WHERE model_name=$1 AND key_id=$2", model, key["id"]))


def test_usage_filters_aggregate_series_and_csv(admin, usage_rows, member, org):
    user, _ = member
    filters = usage_rows
    rows = _get(admin, "usage", **filters)
    assert [row["req_id"] for row in rows] == [user["username"] + suffix for suffix in "cba"]
    assert all(row["username"] == user["username"] and row["org_name"] == org["name"] for row in rows)
    assert _get(admin, "usage", **filters, offset=1, limit=1) == rows[1:2]
    assert _get(admin, "usage", **filters, task="embeddings", status="503") == rows[:1]
    assert _get(admin, "usage", **filters, task="embeddings", status="2xx") == []
    assert _get(admin, "usage", **filters, task="completions", status="5xx") == []
    for field in ("user_id", "key_id", "org_id"):
        assert _get(admin, "usage", **{**filters, field: -1}) == []

    success = {**filters, "status": "2xx", "task": "completions"}
    assert _get(admin, "usage/aggregate", **success) == [
        {"model_name": filters["model"], "requests": 2, "prompt_tokens": 10, "completion_tokens": 7, "total_tokens": 17}
    ]
    assert _get(admin, "usage/latency", **filters) == {"samples": 2, "avg_ms": 20, "p50_ms": 10, "p95_ms": 30}
    points = _get(admin, "usage/series", bucket="minute", **success)
    assert len(points) == 61
    assert all(b["ts"] - a["ts"] == 60 for a, b in zip(points, points[1:]))
    assert sum(p["requests"] for p in points) == 2
    assert sum(p["total_tokens"] for p in points) == 17

    response = admin.get("/admin/usage/export", params=success)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "usage_export.csv" in response.headers["content-disposition"]
    exported = list(csv.DictReader(io.StringIO(response.text)))
    assert [int(row["id"]) for row in exported] == [row["id"] for row in rows[1:]]
    assert all(row["model"] == filters["model"] for row in exported)
    assert sum(int(row["total_tokens"]) for row in exported) == 17


def test_deletions_preserve_history_and_detach_references(admin, usage_rows, signed_in, tag):
    uid, oid = usage_rows["user_id"], usage_rows["org_id"]
    _json(admin.delete(f"/admin/orgs/{oid}"))
    assert _get(admin, "orgs", q=tag) == []
    user, = _get(admin, "users", q=tag)
    assert user["org_id"] is None
    key, = _get(admin, "keys", user_id=uid)
    assert key["org_id"] is None and key["org_name"] is None
    _json(admin.delete(f"/admin/users/{uid}"))
    _json(signed_in.get("/auth/me"), 401)
    assert _get(admin, "users", q=tag) == []
    detached, = _get(admin, "keys", q=key["prefix"])
    assert detached["user_id"] is None and detached["username"] is None
    history = _get(admin, "usage", model=usage_rows["model"])
    assert len(history) == 4
    assert all(row["user_id"] is None and row["org_id"] is None and row["key_id"] == key["id"] for row in history)


def test_usage_bucket_errors_and_stream_metrics(admin):
    for params in ({"bucket": "week"}, {"bucket": "minute", "hours": 49}):
        _json(admin.get("/admin/usage/series", params=params), 400)
    metrics = _get(admin, "usage/ttft")
    assert metrics["samples"] >= 0
    p50, p95 = metrics["p50_s"], metrics["p95_s"]
    if metrics["samples"]:
        assert 0 <= p50 <= p95
    else:
        assert p50 is None and p95 is None


def test_deployment_and_bundle_reads(admin, tag):
    assert _get(admin, "deployment/status") == {"status": "idle"}
    assert _get(admin, "deployment/jobs", limit=1) == {"jobs": []}
    missing = _json(admin.get(f"/admin/deployment/jobs/{tag}"), 404)
    assert missing["error"]["message"] == "job_not_found"
    assert _get(admin, "bundles/status") == {"job": None}
    locations = _get(admin, "bundles/locations")["locations"]
    root = next(row for row in locations if row["path"] == os.getenv("CORTEX_EXPORT_DIR", "/var/cortex/exports"))
    assert root["free_bytes"] >= 0 and isinstance(root["bundles"], list)
    path = root["path"] + "/" + tag
    dump = _get(admin, "deployment/database-dump", output_dir=path)
    assert dump == {"exists": False, "error": "dump_not_found", "path": path + "/db/cortex.sql"}
    _json(admin.get("/admin/deployment/database-dump", params={"output_dir": tag}), 400)
    missing = _json(admin.get("/admin/bundles/scan", params={"path": path}), 400)
    assert "bundle.json" in missing["error"]["message"]
    _json(admin.get("/admin/bundles/scan", params={"path": tag}), 400)
