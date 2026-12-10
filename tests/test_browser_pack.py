from __future__ import annotations

import pytest

from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.tool_specs import spec_for
from tests.platform.app import GuardHarness
from tests.platform.fs import make_config

pytestmark = pytest.mark.browser


_BROWSER_TOOLS = {"browser_open", "browser_snapshot", "browser_act", "browser_close"}
_FILE_URL = "file:///browser-pack-test/missing.txt"


@pytest.fixture
def browser_config(tmp_path):
    pytest.importorskip("playwright", exc_type=ModuleNotFoundError)
    cfg = make_config(tmp_path)
    cfg.browser.enabled = True
    return cfg


@pytest.mark.parametrize("mode", ["guarded_workspace", "strict_readonly"])
async def test_browser_pack_hidden(tmp_path, mode):
    cfg = make_config(tmp_path, mode=mode)
    if mode == "strict_readonly":
        cfg.browser.enabled = True
    async with GuardHarness(tmp_path, config=cfg) as h:
        listed = await h.rpc("tools/list")
        assert _BROWSER_TOOLS.isdisjoint(tool["name"] for tool in listed["body"]["result"]["tools"])
        result = await h.call("browser_open", {"url": "about:blank"})
        assert result["is_error"] and result["data"]["code"] == "UNKNOWN_TOOL"


async def test_browser_pack_schema(tmp_path, browser_config):
    async with GuardHarness(tmp_path, config=browser_config) as h:
        listed = await h.rpc("tools/list")
    schemas = {tool["name"]: tool for tool in listed["body"]["result"]["tools"] if tool["name"].startswith("browser_")}
    assert schemas.keys() == _BROWSER_TOOLS
    inputs = {name: schema["inputSchema"] for name, schema in schemas.items()}
    assert set(inputs["browser_open"]["properties"]) == {"url", "session_id", "profile", "headless", "wait_until"}
    assert inputs["browser_open"]["required"] == ["url"]
    assert set(inputs["browser_snapshot"]["properties"]) == {"session_id", "include_text", "include_elements", "screenshot", "full_page"}
    assert set(inputs["browser_act"]["properties"]) == {"session_id", "action", "selector", "text", "key", "url", "ms", "delta_y"}
    assert inputs["browser_act"]["required"] == ["action"]
    assert set(inputs["browser_act"]["properties"]["action"]["enum"]) == {"click", "fill", "press", "goto", "wait", "scroll"}
    assert set(inputs["browser_close"]["properties"]) == {"session_id"}
    assert {name for name, schema in schemas.items() if schema["annotations"]["readOnlyHint"]} == {"browser_snapshot"}


@pytest.mark.parametrize(("mode", "effect"), [
    ("guarded_workspace", "allow"), ("turbo", "allow"), ("approval_all", "ask"), ("strict_readonly", "deny"),
])
def test_browser_policy_modes(tmp_path, mode, effect):
    cfg = make_config(tmp_path, mode=mode)
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace, mode=cfg.policy.mode)
    for tool, args in (
        ("browser_open", {"url": "about:blank"}),
        ("browser_act", {"action": "goto", "url": "about:blank"}),
        ("browser_act", {"action": "wait", "Action": "goto", "url": _FILE_URL}),
        ("browser_act", {"Action": " Scroll "}),
        ("browser_close", {"session_id": "*"}),
    ):
        decision = engine.evaluate(tool, args, spec_for(tool))
        assert decision.effect == effect, (tool, args, decision)
        if effect == "ask":
            assert decision.risk == "moderate", decision
    assert engine.evaluate("browser_snapshot", {}, spec_for("browser_snapshot")).allowed


@pytest.mark.parametrize("tool", ["browser_open", "browser_act"])
def test_browser_policy_navigation_urls(tmp_path, tool):
    cfg = make_config(tmp_path, mode="approval_all")
    engine = PolicyEngine(cfg.policy_config(), cfg.workspace, mode=cfg.policy.mode)
    action = {"Action": " GOTO "} if tool == "browser_act" else {}
    for url_args, effect in (
        ({"url": " HTTP://example.invalid ", "Url": _FILE_URL}, "ask"),
        ({"Url": "https://example.invalid"}, "ask"),
        ({"url": "about:blank"}, "ask"),
        ({"Url": "data:text/plain,browser-pack-fixture"}, "ask"),
        ({"url": _FILE_URL, "Url": "about:blank"}, "deny"),
        ({"Url": _FILE_URL}, "deny"),
        ({"url": "custom:browser-pack-fixture"}, "deny"),
        ({"url": "relative-fixture.html"}, "deny"),
        ({"url": "https://"}, "deny"),
        ({"url": "   ", "Url": "about:blank"}, "deny"),
        ({}, "deny"),
    ):
        decision = engine.evaluate(tool, {**action, **url_args}, spec_for(tool))
        assert decision.effect == effect, (url_args, decision)


async def test_browser_approval_all_checks_before_dispatch(tmp_path, browser_config):
    browser_config.policy.mode = "approval_all"
    async with GuardHarness(tmp_path, config=browser_config) as h:
        for tool, args in (
            ("browser_open", {"url": _FILE_URL, "Url": "about:blank"}),
            ("browser_act", {"action": "goto", "Action": "wait", "Url": _FILE_URL}),
        ):
            result = await h.call(tool, args)
            assert result["is_error"] and result["data"]["code"] == "DENIED", result
        assert not h.runtime.approvals.pending(h.session_id)

        args = {"session_id": "approval-test"}
        pending = await h.call("browser_close", args)
        assert pending["is_error"] and pending["data"]["code"] == "APPROVAL_REQUIRED", pending
        assert pending["data"]["risk"] == "moderate"
        approval_id = pending["data"]["approval_id"]
        response = await h.console_post(f"/api/local/approvals/{approval_id}", {"outcome": "allow_once"})
        assert response.status_code == 200, response.text
        assert not (await h.call("browser_close", args))["is_error"]


async def test_browser_local_chromium_navigation(tmp_path, browser_config):
    browser_config.browser.navigation_timeout_s = 5
    async with GuardHarness(tmp_path, config=browser_config) as h:
        try:
            opened = await h.call("browser_open", {"url": " data:text/plain,browser-pack-fixture ", "Url": _FILE_URL})
            if opened["is_error"] and opened["data"].get("error", "").startswith(
                "Error: BrowserType.launch: Executable doesn't exist at "
            ):
                pytest.skip("Playwright Chromium headless executable is not installed")
            assert not opened["is_error"], opened
            snapshot = await h.call("browser_snapshot", {"include_elements": False, "screenshot": False})
            assert not snapshot["is_error"], snapshot
            assert snapshot["data"]["text"].strip() == "browser-pack-fixture"

            await h.runtime.set_mode("approval_all")
            arguments = {"Action": " GOTO ", "Url": " about:blank "}
            pending = await h.call("browser_act", arguments)
            assert pending["data"]["code"] == "APPROVAL_REQUIRED", pending
            still_on_fixture = await h.call("browser_snapshot", {"include_elements": False})
            assert still_on_fixture["data"]["text"].strip() == "browser-pack-fixture"
            approval_id = pending["data"]["approval_id"]
            approved = await h.console_post(f"/api/local/approvals/{approval_id}", {"outcome": "allow_once"})
            assert approved.status_code == 200, approved.text
            navigated = await h.call("browser_act", arguments)
            assert not navigated["is_error"], navigated
            assert navigated["data"]["url"] == "about:blank"
            await h.runtime.set_mode("guarded_workspace")
            assert not (await h.call("browser_close"))["is_error"]
            assert (await h.call("browser_snapshot"))["is_error"]
        finally:
            await h.toolset.browser.close()
