"""Playwright acceptance tests for the isolated UI and real local inference."""
import os
from pathlib import Path
import re
from urllib.parse import urlparse
from uuid import uuid4

import pytest

pytestmark = pytest.mark.live

PAGES = {
    "models": "Models",
    "chat": "Chat Playground",
    "deployment": "Transfer",
    "health": "Health",
    "keys": "All API Keys",
    "orgs": "Organizations & Programs",
    "system": "System Monitor",
    "usage": "Usage",
    "users": "Users",
    "guide": "Documentation & Guides",
}


@pytest.fixture(scope="module")
def browser_page():
    url = os.getenv("CORTEX_TEST_UI_URL")
    if not url or os.getenv("CORTEX_TEST_ISOLATED") != "1":
        pytest.skip("requires CORTEX_TEST_UI_URL and a disposable Cortex stack")
    from playwright.sync_api import sync_playwright, expect

    gateway = os.environ["CORTEX_GATEWAY_URL"]
    for address in (url, gateway):
        assert urlparse(address).hostname in {"localhost", "127.0.0.1", "::1"}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CORTEX_TEST_CHROMIUM"))
        page = browser.new_page(base_url=url, viewport={"width": 1440, "height": 940})
        page.set_default_timeout(30000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.on("response", lambda r: errors.append((r.status, urlparse(r.url).path))
                if r.status >= 500 and urlparse(r.url).netloc == urlparse(gateway).netloc else None)
        page.goto("/login?next=/chat")
        # Check the runtime config before submitting even disposable credentials.
        page.wait_for_function("expected => window.__CORTEX_CONFIG__?.gatewayUrl === expected", arg=gateway)
        page.wait_for_load_state("networkidle")
        page.locator('input[name="username"]').fill(os.getenv("CORTEX_TEST_ADMIN_USER", "admin"))
        page.locator('input[name="password"]').fill(os.environ["CORTEX_TEST_ADMIN_PASS"])
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.wait_for_url(lambda u: urlparse(u).path != "/login")
        expect(page.get_by_text("Chat Playground", exact=True).first).to_be_visible(timeout=30000)
        try:
            yield page
        finally:
            browser.close()
        assert not errors, errors


def capture(page, name):
    folder = os.getenv("CORTEX_TEST_SCREENSHOTS")
    if folder:
        page.screenshot(path=Path(folder) / (name + ".png"))


@pytest.mark.parametrize("path", list(PAGES))
def test_admin_page(browser_page, path):
    from playwright.sync_api import expect

    page = browser_page
    response = page.goto("/" + path)
    assert response.ok
    expect(page.get_by_text(PAGES[path], exact=True).first).to_be_visible(timeout=30000)
    expect(page.get_by_text("Something went wrong", exact=False)).to_have_count(0)
    capture(page, path)


@pytest.mark.parametrize(("engine", "interrupt"), [
    ("LLAMACPP", False), ("VLLM", False), ("LLAMACPP", True),
])
def test_stream_reopen_and_delete(browser_page, engine, interrupt):
    from playwright.sync_api import expect

    page = browser_page
    model = os.getenv(f"CORTEX_TEST_{engine}_CHAT")
    if not model:
        pytest.skip(f"No {engine} chat model configured")
    page.goto("/chat")
    picker = page.get_by_role("combobox", name="Model", exact=True)
    picker.select_option(value=model)
    for prefix in ("LLAMACPP", "VLLM"):
        embed = os.getenv(f"CORTEX_TEST_{prefix}_EMBED")
        if embed:
            expect(picker.get_by_role("option", name=embed, exact=True)).to_have_count(0)
    marker = uuid4().hex[:8]
    prompt = f"{marker}: Reply with only the word ORBIT. /no_think"
    page.get_by_role("textbox", name="Message", exact=True).fill(prompt)
    if interrupt:
        # Drop the terminator on the first request. Retry goes to the real model.
        page.route("**/v1/chat/completions", lambda route: route.fulfill(
            content_type="text/event-stream",
            body='data: {"choices":[{"delta":{"content":"incomplete"}}]}\n\n',
            headers={"Access-Control-Allow-Origin": os.environ["CORTEX_TEST_UI_URL"].rstrip("/"),
                     "Access-Control-Allow-Credentials": "true"},
        ), times=1)
    with page.expect_response(lambda r: r.url.endswith("/v1/chat/sessions") and r.request.method == "POST") as created:
        page.get_by_role("button", name="Send message").click()
    assert created.value.ok
    session_id = created.value.json()["id"]
    session_url = f"{os.environ['CORTEX_GATEWAY_URL'].rstrip('/')}/v1/chat/sessions/{session_id}"
    try:
        log = page.get_by_role("log")
        if interrupt:
            expect(log).to_contain_text("stream ended early")
            assert page.request.get(session_url).json()["messages"] == []
            capture(page, "interrupted")
            log.get_by_role("button", name="Retry").click()
        expect(log).to_have_attribute("aria-busy", "false", timeout=90000)
        expect(picker).to_be_disabled()
        nav = page.get_by_role("navigation", name="Conversations")
        entry = nav.get_by_role("button", name=re.compile("^" + marker))
        expect(entry).to_contain_text("2 messages", timeout=20000)
        stored = page.request.get(session_url).json()["messages"]
        assert [msg["role"] for msg in stored] == ["user", "assistant"]
        assert stored[0]["content"] == prompt and "ORBIT" in stored[1]["content"].upper()
        capture(page, "retry" if interrupt else engine.lower() + "-reply")
        page.reload()
        entry.click()
        expect(picker).to_have_value(model)
        expect(log).to_contain_text("ORBIT")
        nav.get_by_role("button", name=re.compile("^Delete chat " + marker)).click()
        expect(entry).to_have_count(0)
        assert page.request.get(session_url).status == 404
    finally:
        # This ID came from our create request. Never use "clear all" for cleanup.
        if page.request.get(session_url).ok:
            assert page.request.delete(session_url).ok
