from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from win_mcp_guard.approval import ApprovalResult
from win_mcp_guard.config import GuardConfig
from win_mcp_guard.console_ui import render_console_html
from win_mcp_guard.mcp_server import create_guard_app
from win_mcp_guard.native_tools import NATIVE_TOOL_SCHEMAS
from win_mcp_guard.policy import PolicyDecision
from win_mcp_guard.proxy import GuardRuntime, create_app
from win_mcp_guard.tool_controls import NATIVE_NAMES, TOOL_GROUP, ToolControls


@pytest.fixture
def config(tmp_path: Path):
    config = GuardConfig()
    config.base_dir = tmp_path
    config.oauth.allow_localhost_no_auth = True
    config.server.require_upstream_auth = False
    config.policy.default_workspace = str(tmp_path)
    return config


@pytest.fixture
def runtime(config):
    runtime = GuardRuntime(config)
    yield runtime
    if hasattr(runtime, "toolset"):
        runtime.toolset.close()
    runtime.tasks.close()


def client_for(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1")


def rpc(name, request_id=1):
    return {"jsonrpc": "2.0", "method": "tools/call", "id": request_id, "params": {"name": name}}


def items(snapshot):
    return {item["name"]: item for group in snapshot["groups"] for item in group["tools"]}


def test_proxy_snapshot_only_counts_current_tools(config):
    config.server.mode = "proxy"
    config.native_tools.disabled_tools = ["remote_absent"]
    controls = ToolControls(config)
    native_enabled = controls.snapshot([])["summary"]["enabled_count"]
    controls.register_upstream_tools(["remote_old"])
    controls.update({"remote_old": True})
    controls.register_upstream_tools(["remote_new"])

    snapshot = controls.snapshot([])
    assert items(snapshot).keys() == NATIVE_NAMES | {"remote_new"}
    assert snapshot["summary"]["total"] == len(NATIVE_NAMES) + 1
    assert snapshot["summary"]["enabled_count"] == native_enabled + 1
    controls.update({"remote_old": False})
    controls.update(reset=True)
    assert not controls.snapshot([])["summary"]["has_overrides"]


def test_tool_controls_in_access_view():
    html = render_console_html()
    access = html.split('id="viewAccess"', 1)[1].split('id="viewConnect"', 1)[0]
    for hook in ("toolControls", "toolsProfile", "toolsSummary", "toolsWarnings", "toolGroups",
                 "enableAllToolsBtn", "resetToolsBtn"):
        assert f'id="{hook}"' in access
    assert 'if (viewName === "access") refreshTools()' in html
    assert 'id="toolsProfile" role="group" aria-label="工具预设档位"' in access
    for profile, label in (("full", "完整"), ("dev", "开发"), ("minimal", "精简")):
        assert f'data-tool-profile="{profile}" aria-pressed="false" title="{label} ({profile})' in access
    assert 'selectSegment($("toolsProfile"), "toolProfile", pendingProfile ?? data.tool_profile)' in html
    assert 'refreshTools({ profile: button.dataset.toolProfile }, button)' in html
    template = access.split('<template id="toolGroupTemplate">', 1)[1].split('</template>', 1)[0]
    header, details = template.split('<details class="tool-group" open>')
    assert 'class="tool-group-wrap"' in header
    assert '<button class="tool-group-switch" type="button" role="checkbox"></button>' in header
    summary = details.split('<summary class="tool-group-summary">', 1)[1].split('</summary>', 1)[0]
    assert all(tag not in summary for tag in ("<button", "<h3", "<h4"))
    assert '<span class="tool-group-title">' in summary and 'class="tool-group-count"' in summary
    assert 'class="tool-chevron"' in summary and 'aria-hidden="true"' in summary
    assert 'details.tool-group:not([open])::details-content' in html
    assert 'transition-behavior: allow-discrete' in html


def test_console_segments_and_motion_boundaries():
    html = render_console_html()
    assert 'indicator.className = "seg-indicator"' in html
    assert 'indicator.setAttribute("aria-hidden", "true")' in html
    assert 'animate && !indicator.hidden' in html and 'new ResizeObserver' in html
    assert 'if (!active?.offsetWidth)' in html and 'translateX(${offsetLeft}px)' in html
    for segment in ("idleModeSegment", "accessModeSegment", "chatModeSegment", "activityFilterSegment"):
        assert f'selectSegment($("{segment}")' in html
    view = html.split("function setView(")[1].split("function renderGuardChrome(")[0]
    assert 'alignSegment(segment)' in view and 'aria-current' in view
    entry = html.split("@starting-style {")[1].split("#themeIcon")[0]
    assert '.approval-tray:not(:empty)' in entry and '.view-panel.active' in entry
    for row in ("activity-row", "step-item", "memory-list", "timeline-entry", "dir-row", "approval-card"):
        assert row not in entry
    reduced = html.split("@media (prefers-reduced-motion: reduce)")[1].split("</style>")[0]
    assert "transition: none" in reduced and "animation: none" in reduced


def test_console_exit_and_copy_feedback():
    html = render_console_html()
    assert 'getComputedStyle(probe).display !== "none"' in html
    assert 'modal.toggleAttribute("data-discrete", canTransitionDisplay())' in html
    assert 'el.setAttribute("data-closing", "")' in html
    assert 'if (!animations.length) return' in html and 'Promise.race([Promise.allSettled(' in html
    assert html.index('await playExit(el)') < html.index('el.remove()')
    assert html.index('await playExit(modal)') < html.index('modal.classList.remove("open")')
    copy = html.split('const copyTimers = new WeakMap();')[1].split('function updateThemeIcon')[0]
    assert '"data-copied" : "data-failed"' in copy and 'copy-check' in copy
    assert 'clearTimeout(copyTimers.get(button))' in copy and 'setTimeout(reset, 1800)' in copy
    assert 'disabled' not in copy and 'if (!document.execCommand("copy"))' in copy
    assert html.count('bindCopy([') == 4


def test_console_theme_does_not_rebind_listeners():
    html = render_console_html()
    theme = html.split('$("themeToggleBtn").addEventListener')[1].split('$("collapseSidebarBtn")')[0]
    assert 'addEventListener' not in theme and 'clearTimeout(themeTimer)' in theme
    assert 'classList.remove("theme-switching"), 180' in theme
    for target in ('$("closeBehaviorBtn")', '$("shutdownAppBtn")'):
        assert html.count(f'{target}.addEventListener("click"') == 1
    assert html.count('window.addEventListener("pagehide"') == 1


def test_tool_controls_update_in_place():
    html = render_console_html()
    controls = html.split('const toolSources =', 1)[1].split('function renderAll()', 1)[0]
    assert 'setAttribute("role", "switch")' in controls
    assert 'setAttribute("aria-checked", checked)' in controls
    assert '"mixed"' in controls and 'checked !== "true"' in controls
    assert 'function renderToolControls(data)' in controls
    assert 'toolGroups.get(key)' in controls and 'view.rows.get(tool.name)' in controls
    assert 'replaceChildren' not in controls and 'innerHTML' not in controls
    assert 'dataset.enabled' in controls and '"is-pending"' in controls
    refresh = controls.split('async function refreshTools(', 1)[1]
    assert refresh.index('pendingTools.set(') < refresh.index('renderToolControls(toolSnapshot)') < refresh.index('await api(')
    assert 'await api("/api/local/tools")' in refresh
    assert 'await loadInitialState()' in refresh.split('if (saved)', 1)[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,group_id", [("standalone", "file_read"), ("proxy", "system")])
async def test_tool_group_batch(runtime, mode, group_id):
    runtime.config.server.mode = mode
    async with client_for(create_guard_app(runtime)) as client:
        client.headers.update({"X-Guard-Local-Token": runtime.local_ui_token})
        endpoint = "/api/local/tools"
        initial = (await client.get(endpoint)).json()
        group = next(group for group in initial["groups"] if group["id"] == group_id)
        names = {tool["name"] for tool in group["tools"] if tool["available"]}
        assert names == {name for name, key in TOOL_GROUP.items() if key == group_id}
        if mode == "standalone":
            assert "file_outline" in names
        else:
            assert items(initial).keys() == NATIVE_NAMES
        for enabled in (False, True):
            response = await client.post(endpoint, json={"tools": dict.fromkeys(names, enabled)})
            assert response.status_code == 200
            snapshot = response.json()
            assert snapshot == (await client.get(endpoint)).json()
            for name, tool in items(snapshot).items():
                if name in names:
                    assert tool["enabled"] is enabled and tool["source"] == "ui"
                else:
                    assert tool == items(initial)[name]
            assert snapshot["summary"]["enabled_count"] == sum(tool["enabled"] for tool in items(snapshot).values())
        assert (await client.post(endpoint, json={"reset": True})).json() == initial


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["standalone", "proxy"])
async def test_tool_changes_refresh_console_prompts(runtime, mode):
    runtime.config.server.mode = mode
    async with client_for(create_guard_app(runtime)) as client:
        client.headers.update({"X-Guard-Local-Token": runtime.local_ui_token})
        runtime.tasks.begin_task(title="同步验证")
        for payload in (None, {"name": "task_context", "enabled": False}, {"reset": True}):
            if payload:
                assert (await client.post("/api/local/tools", json=payload)).status_code == 200
            prompts = (await client.get("/api/local/state")).json()["prompts"]
            assert not prompts["is_custom_prompt"]
            for key in ("gemini_system_prompt", "active_handoff_prompt"):
                assert prompts[key]
                assert ("task_context" in prompts[key]) == (payload is None or "reset" in payload)


def test_catalog_and_hot_cache(runtime):
    create_guard_app(runtime)
    tools = runtime.toolset
    controls = runtime.tool_controls
    assert controls is tools.tool_controls is runtime.native_tools.tool_controls
    schemas = tools.all_tool_schemas()
    assert len(schemas) == len(TOOL_GROUP) == 32
    assert {schema["name"] for schema in schemas} == set(TOOL_GROUP)
    assert set(NATIVE_TOOL_SCHEMAS) == NATIVE_NAMES and len(NATIVE_NAMES) == 7
    assert TOOL_GROUP["file_outline"] == "file_read"
    config = runtime.config.native_tools
    config.tool_profile = "minimal"
    minimal = {schema["name"] for schema in tools.tool_schemas()}
    assert len(minimal) == 11 and "file_outline" in minimal
    config.tool_profile = "dev"
    config.everything.enabled = True
    assert len(tools.tool_schemas()) == 21
    config.disabled_tools = [" file_outline ", "file_delete"]
    config.machine_profile.enabled = False
    state = items(controls.snapshot(schemas))
    assert state["file_outline"]["source"] == state["file_delete"]["source"] == "config"
    assert state["machine_profile"]["source"] == "config"
    assert state["image_view"]["source"] == "profile"
    assert state["file_read"]["source"] == "default"
    controls.update({"file_outline": True, "image_view": True, "machine_profile": True, "file_read": False})
    enabled = {schema["name"] for schema in tools.tool_schemas()}
    assert {"file_outline", "image_view", "machine_profile"} <= enabled
    assert not tools.is_readonly_tool("file_read") and "file_read" not in enabled
    assert items(controls.snapshot(schemas))["machine_profile"]["source"] == "ui"
    controls.update(reset=True)
    config.tool_profile = "full"
    config.enabled = False
    assert controls.is_enabled("image_view") and not controls.is_enabled("task_begin")
    assert not controls.is_enabled("file_outline")


def test_missing_dep_and_optional_switch(config, monkeypatch):
    config.native_tools.enable_browser_tools = False
    config.native_tools.tool_profile = "minimal"
    monkeypatch.setattr("win_mcp_guard.tool_controls._has_module", lambda name: False)
    controls = ToolControls(config, tasks_available=False)
    controls.update({"gui_list": True, "browser_open": True, "task_begin": True})
    state = items(controls.snapshot([]))
    for name in ("gui_list", "browser_open", "task_begin"):
        assert not state[name]["available"] and not state[name]["enabled"]
        assert state[name]["source"] == "missing_dep"
    controls.update(reset=True)
    monkeypatch.setattr("win_mcp_guard.tool_controls._has_module", lambda name: True)
    controls = ToolControls(config)
    assert items(controls.snapshot([]))["browser_open"]["source"] == "config"
    controls.update({"browser_open": True})
    assert controls.is_enabled("browser_open")


def test_persistence_and_atomic_failure(config, monkeypatch, caplog):
    controls = ToolControls(config)
    path = config.base_dir / "state/tools_state.json"
    controls.update({"file_read": False})
    assert not ToolControls(config).is_enabled("file_read")
    with monkeypatch.context() as patch:
        patch.setattr("os.replace", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            controls.update(reset=True)
    assert not controls.is_enabled("file_read") and not ToolControls(config).is_enabled("file_read")
    assert not list(path.parent.glob("*.tmp"))
    for profile in ("invalid", [], False):
        path.write_text(json.dumps({"profile": profile, "overrides": {"file_read": False}}), encoding="utf-8")
        restored = ToolControls(config)
        assert restored.active_profile == "full" and not restored.is_enabled("file_read")
        assert "invalid profile" in caplog.text
    path.write_text('{"overrides":{"file_read":0}}', encoding="utf-8")
    assert ToolControls(config).is_enabled("file_read")
    path.write_text("{", encoding="utf-8")
    assert ToolControls(config).is_enabled("file_read") and "tools_state.json" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["standalone", "proxy"])
async def test_profile_switch(runtime, mode):
    config = runtime.config
    config.server.mode = mode
    config.native_tools.tool_profile = "dev"
    config.native_tools.everything.enabled = True
    config.native_tools.desktop_notify.enabled = True
    config.native_tools.machine_profile.enabled = True
    path = config.base_dir / "state/tools_state.json"
    endpoint = "/api/local/tools"
    async with client_for(create_guard_app(runtime)) as client:
        client.headers.update({"X-Guard-Local-Token": runtime.local_ui_token})
        if mode == "proxy":
            runtime.tool_controls.register_upstream_tools(["image_view"])
        initial = (await client.get(endpoint)).json()
        for profile, native_count in (("minimal", 4), ("dev", 5), ("full", 7)):
            changed = await client.post(endpoint, json={"tools": {"task_begin": False}})
            assert not items(changed.json())["task_begin"]["enabled"]
            response = await client.post(endpoint, json={"profile": profile})
            assert response.status_code == 200
            snapshot = response.json()
            assert snapshot == (await client.get(endpoint)).json()
            assert snapshot["config_tool_profile"] == "dev"
            assert snapshot["tool_profile"] == snapshot["summary"]["tool_profile"] == profile
            assert snapshot["profile_overridden"] == snapshot["summary"]["has_overrides"] == (profile != "dev")
            assert json.loads(path.read_text(encoding="utf-8")) == {
                "version": 1, "profile": None if profile == "dev" else profile, "overrides": {},
            }
            assert ToolControls(config).active_profile == profile
            enabled = {name for name, tool in items(snapshot).items() if tool["enabled"]}
            assert "task_begin" in enabled and len(enabled & NATIVE_NAMES) == native_count
            assert enabled == {name for name in items(snapshot) if runtime.tool_enabled(name)}
            if mode == "proxy":
                assert "image_view" in enabled
            else:
                assert enabled == {schema["name"] for schema in runtime.toolset.tool_schemas()}
                assert ("image_view" in enabled) == (profile == "full")
            assert any(event.tool == "tool_controls" and profile in event.summary for event in runtime.event_bus.recent(5))
        await client.post(endpoint, json={"tools": {"task_begin": False}})
        assert ToolControls(config).active_profile == "full"
        assert (await client.post(endpoint, json={"reset": True})).json() == initial
        assert ToolControls(config).active_profile == "dev"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["standalone", "proxy"])
async def test_local_api(runtime, mode):
    runtime.config.server.mode = mode
    headers = {"X-Guard-Local-Token": runtime.local_ui_token}
    endpoint = "/api/local/tools"
    async with client_for(create_guard_app(runtime)) as client:
        assert (await client.get(endpoint)).status_code == 401
        assert (await client.post(endpoint)).status_code == 401
        client.headers.update(headers)
        assert (await client.get(endpoint, headers={"X-Forwarded-For": "10.0.0.1"})).status_code == 403
        initial = (await client.get(endpoint)).json()
        assert initial["summary"]["total"] == (32 if mode == "standalone" else 7)
        assert (await client.post(endpoint, content="{")).status_code == 400
        for payload in [[], {}, {"reset": 1}, {"tools": {}}, {"tools": []}, {"tools": {"task_begin": 1}},
                        {"tools": {"task_begin": False, "unknown": True}}, {"name": [], "enabled": True},
                        {"reset": True, "tools": {"task_begin": False}}, {"reset": True, "profile": "dev"},
                        {"profile": "DEV"}, {"profile": ""}, {"profile": None}, {"profile": []}, {"profile": True}]:
            assert (await client.post(endpoint, json=payload)).status_code == 400
        assert runtime.tool_enabled("task_begin")
        changed = (await client.post(endpoint, json={"name": "task_begin", "enabled": False})).json()
        assert not items(changed)["task_begin"]["enabled"]
        assert changed["summary"]["schema_bytes_enabled"] < initial["summary"]["schema_bytes_enabled"]
        assert (await client.get("/api/local/state")).json()["tools_summary"] == changed["summary"]
        assert (await client.post(endpoint, json={"tools": {"task_report": False}})).status_code == 200
        assert (await client.post(endpoint, json={"reset": True})).json() == initial
        assert any(event.tool == "tool_controls" for event in runtime.event_bus.recent(10))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,name", [("standalone", "file_read"), ("proxy", "file_read"), ("proxy", "task_begin")])
async def test_validation_and_approval_recheck(runtime, mode, name, monkeypatch):
    runtime.config.server.mode = mode
    app = create_guard_app(runtime)
    controls = runtime.tool_controls
    controls.register_upstream_tools(["file_read"])
    evaluate = Mock(return_value=PolicyDecision("approve", "low", "test", "test", "test"))
    monkeypatch.setattr(runtime.policy, "evaluate", evaluate)
    execute = AsyncMock(side_effect=AssertionError("unexpected execution"))
    monkeypatch.setattr(getattr(runtime, "toolset", runtime.native_tools), "call", execute)

    async def approve(**kwargs):
        controls.update({name: False})
        return ApprovalResult(outcome="allow_once")

    monkeypatch.setattr(runtime.approval, "request_approval", approve)
    async with client_for(app) as client:
        invalid = [dict(rpc(name, index), params=params) for index, params in enumerate(
            [[], [1], 42, None, {}, {"name": 1}, {"name": "   "}, {"name": []}])]
        assert (await client.post("/mcp", json=invalid[1])).json()["error"]["code"] == -32602
        batch = (await client.post("/mcp", json=invalid)).json()
        assert len(batch) == len(invalid) and all(reply["error"]["code"] == -32602 for reply in batch)
        controls.update({name: False})
        assert "disabled" in (await client.post("/mcp", json=rpc(name))).text
        evaluate.assert_not_called()
        controls.update({name: True})
        assert "disabled" in (await client.post("/mcp", json=rpc(name))).text
        evaluate.assert_called_once()
        execute.assert_not_awaited()
        assert runtime.event_bus.recent(10)[-1].outcome == "denied"


def test_dynamic_guidance_and_gate(runtime):
    tasks = runtime.tasks
    names = {"console_say", "task_begin", "task_context", "task_report", "file_outline", "file_read"}
    assert all(name in tasks.get_custom_instructions()[0] for name in names)
    runtime.tool_controls.update(dict.fromkeys(names, False))
    for text in (tasks.get_custom_instructions()[0], tasks.build_effective_mcp_instructions()):
        assert all(name not in text for name in names)
        assert "file_grep" in text
    tasks.add_user_note("reply", mode="reply")
    tasks.add_user_note("ordinary")
    assert tasks.check_execution_gate("file_list") is None
    assert [note["message"] for note in tasks.pop_pending_user_notes()] == ["reply", "ordinary"]
    tasks.pause_ai("stop")
    gate = tasks.check_execution_gate("file_list")
    assert gate["gate"] == "paused" and "console_say" not in gate["message"]
    for grep in (True, False):
        runtime.tool_controls.update({"file_grep": grep})
        preview, path = tasks.spill_oversized_text("abc\n" * 3000, tool_name="file_read", inline_max_chars=1000)
        assert path and "`file_outline" not in preview and "`file_read" not in preview
        assert ("`file_grep" in preview) == grep
    runtime.tool_controls.update(reset=True)
    assert "console_say" in tasks.get_custom_instructions()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("format_name", ["json", "sse", "batch"])
async def test_proxy_lists_and_mixed_202(runtime, format_name, monkeypatch):
    config = runtime.config.native_tools
    config.enabled = False
    config.tool_profile = "minimal"
    config.disabled_tools = ["remote_off"]
    controls = runtime.tool_controls
    monkeypatch.setitem(controls._missing, "browser", "missing")
    assert not controls.is_enabled("browser_open")
    requests = []

    def upstream(request):
        body = json.loads(request.content)
        requests.append(body)
        if isinstance(body, list) and body[0]["method"] == "notifications/initialized":
            return httpx.Response(202)
        tools = [{"name": name} for name in ("browser_open", "remote_off", "task_begin", "remote")]
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}}
        if format_name == "sse":
            return httpx.Response(200, text=f"data: {json.dumps(reply)}\n\n", headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=[reply] if format_name == "batch" else reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), base_url="http://upstream") as remote:
        async with client_for(create_app(runtime, http_client=remote)) as client:
            listing = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
            response = await client.post("/mcp", json=[listing] if format_name == "batch" else listing)
            result = json.loads(response.text.removeprefix("data: "))
            if isinstance(result, list):
                result = result[0]
            assert [schema["name"] for schema in result["result"]["tools"]] == ["browser_open", "remote"]
            assert "disabled" in (await client.post("/mcp", json=rpc("task_begin"))).text
            note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            response = await client.post("/mcp", json=[rpc("task_begin", 47), note])
            assert response.status_code == 200 and response.json()[0]["id"] == 47
            assert len(requests) == 2 and requests[-1] == [note]
    controls.update({"remote": False, "remote_off": True})
    controls.register_upstream_tools(["later"])
    controls.update({"later": False, "remote": True})
    for name in ("browser_open", "file_read", "unknown"):
        with pytest.raises(ValueError):
            controls.update({name: False})
