from __future__ import annotations

import io
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from win_mcp_guard.config import (
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    RedactorConfig,
    ServerConfig,
    ShellPoolConfig,
    TunnelConfig,
    UpdaterConfig,
)
from win_mcp_guard.console_ui import render_console_html
from win_mcp_guard.event_bus import EventBus
from win_mcp_guard.mcp_server import create_guard_app
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.updater import (
    ReleaseInfo,
    UpdateManager,
    _safe_extract_managed_zip,
    is_newer_version,
    parse_semver,
)


def _make_cfg(
    tmp_path: Path,
    *,
    tunnel_mode: str = "named",
    updater_enabled: bool = True,
) -> GuardConfig:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return GuardConfig(
        base_dir=tmp_path,
        server=ServerConfig(mode="standalone", console_enabled=True),
        oauth=OAuthConfig(enabled=True, allow_localhost_no_auth=True, state_dir="state"),
        tunnel=TunnelConfig(mode=tunnel_mode),  # type: ignore[arg-type]
        policy=PolicyConfig(mode="turbo", default_workspace=str(ws), writable_roots=[str(ws)]),
        redactor=RedactorConfig(enabled=True),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            shell_pool=ShellPoolConfig(enabled=False),
        ),
        updater=UpdaterConfig(enabled=updater_enabled, auto_check=False, auto_apply=False, notify_toast=False),
    )


def test_semver_comparison_and_prerelease_ordering() -> None:
    assert parse_semver("v0.7.0") == (0, 7, 0, 1, "")
    assert parse_semver("0.10.2") == (0, 10, 2, 1, "")
    assert is_newer_version("v0.10.0", "0.9.9") is True
    assert is_newer_version("v0.7.0", "0.7.0-rc.1") is True
    assert is_newer_version("0.7.0-rc.1", "0.7.0") is False
    assert is_newer_version("0.7.0", "0.7.0") is False
    assert is_newer_version("not-a-version", "0.7.0") is False


def test_check_for_updates_api_and_302_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path)
    bus = EventBus(tmp_path / "audit.jsonl")
    try:
        mgr = UpdateManager(cfg, event_bus=bus, current_version="0.6.1")

        # 1. Mock GitHub REST API 200 response
        class _FakeClientOk:
            def __init__(self, **_kwargs: Any):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args: Any):
                return False

            def get(self, url: str, **_kwargs: Any):
                if "api.github.com" in url:
                    return httpx.Response(
                        200,
                        json={
                            "tag_name": "v0.7.0",
                            "name": "WinMCP Guard v0.7.0 — 自动检测与一键热更新",
                            "body": "### 亮点\n- 新增后台自动检测\n- 支持 Git 与 ZIP 双模式热更新",
                            "html_url": "https://github.com/Tookiiiii/win-mcp-guard/releases/tag/v0.7.0",
                            "published_at": "2026-12-23T10:00:00Z",
                        },
                    )
                raise AssertionError(f"Unexpected URL: {url}")

        monkeypatch.setattr("win_mcp_guard.updater.httpx.Client", _FakeClientOk)
        res = mgr.check_for_updates(force=True)
        assert res["ok"] is True
        upd = res["update"]
        assert upd["state"] == "available"
        assert upd["update_available"] is True
        assert upd["latest_version"] == "0.7.0"
        assert upd["latest_tag"] == "v0.7.0"
        assert "后台自动检测" in upd["release_notes"]

        # 2. Mock GitHub REST API 403 rate limit -> falls back cleanly to 302 /releases/latest redirect!
        class _FakeClientRateLimited:
            def __init__(self, **_kwargs: Any):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args: Any):
                return False

            def get(self, url: str, **_kwargs: Any):
                if "api.github.com" in url:
                    return httpx.Response(403, json={"message": "API rate limit exceeded"})
                return httpx.Response(
                    302,
                    headers={"location": "https://github.com/Tookiiiii/win-mcp-guard/releases/tag/v0.8.0"},
                )

        monkeypatch.setattr("win_mcp_guard.updater.httpx.Client", _FakeClientRateLimited)
        res2 = mgr.check_for_updates(force=True)
        assert res2["ok"] is True
        assert res2["update"]["latest_tag"] == "v0.8.0"
        assert res2["update"]["latest_version"] == "0.8.0"
    finally:
        bus.close()


def test_git_mode_hot_update_dirty_guard_and_fast_forward(tmp_path: Path) -> None:
    # Build a real local bare Git remote + user clone
    remote_dir = tmp_path / "remote.git"
    clone_dir = tmp_path / "clone"
    subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote_dir), str(clone_dir)], check=True, capture_output=True)

    def _git(args: list[str], cwd: Path = clone_dir) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    _git(["config", "user.email", "test@example.com"])
    _git(["config", "user.name", "Tester"])
    _git(["checkout", "-B", "main"])

    # Commit v0.7.0
    (clone_dir / "src" / "win_mcp_guard").mkdir(parents=True, exist_ok=True)
    (clone_dir / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.7.0"\n', encoding="utf-8")
    (clone_dir / "pyproject.toml").write_text('[project]\nname = "win-mcp-guard"\nversion = "0.7.0"\n', encoding="utf-8")
    _git(["add", "."])
    _git(["commit", "-m", "v0.7.0"])
    _git(["push", "-u", "origin", "main"])

    # Push v0.7.1 from a second publisher clone (keeping pyproject.toml identical -> skips pip!)
    pub_dir = tmp_path / "pub"
    subprocess.run(["git", "clone", str(remote_dir), str(pub_dir)], check=True, capture_output=True)
    _git(["config", "user.email", "pub@example.com"], cwd=pub_dir)
    _git(["config", "user.name", "Publisher"], cwd=pub_dir)
    _git(["checkout", "main"], cwd=pub_dir)
    (pub_dir / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.7.1"\n', encoding="utf-8")
    _git(["add", "."], cwd=pub_dir)
    _git(["commit", "-m", "v0.7.1"], cwd=pub_dir)
    _git(["tag", "v0.7.1"], cwd=pub_dir)
    _git(["push", "origin", "main", "--tags"], cwd=pub_dir)

    # Add an untracked user-private config file (must survive update untouched!)
    (clone_dir / "config.local.yaml").write_text("# private config\n", encoding="utf-8")

    cfg = _make_cfg(clone_dir)
    bus = EventBus(clone_dir / "logs" / "audit.jsonl")
    try:
        mgr = UpdateManager(cfg, event_bus=bus, current_version="0.7.0")
        assert mgr.install_method == "git"
        mgr._latest = ReleaseInfo(
            tag="v0.7.1",
            version="0.7.1",
            title="v0.7.1",
            notes_summary="hotfix",
            html_url="https://github.com/Tookiiiii/win-mcp-guard/releases/tag/v0.7.1",
            zipball_url="https://github.com/Tookiiiii/win-mcp-guard/archive/refs/tags/v0.7.1.zip",
        )

        # 1. Pending approval blocks update
        blocked = mgr.apply_update(pending_approvals=1)
        assert blocked["ok"] is False
        assert "待审批" in blocked["detail"]

        # 2. Dirty tracked file blocks update safely
        (clone_dir / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.7.0-dirty"\n', encoding="utf-8")
        dirty_res = mgr.apply_update()
        assert dirty_res["ok"] is False
        assert "未提交修改" in dirty_res["detail"]

        # Restore tracked file (untracked config.local.yaml stays present!)
        _git(["checkout", "--", "src/win_mcp_guard/__init__.py"])

        # 3. Clean fast-forward succeeds, skips pip, invokes restart callback with rollback metadata
        restarts: list[tuple[dict[str, Any], str]] = []

        def _fake_restart(meta: dict[str, Any], tag: str) -> bool:
            restarts.append((meta, tag))
            return True

        ok_res = mgr.apply_update(on_restart=_fake_restart)
        assert ok_res["ok"] is True
        assert ok_res["updated_to"] == "v0.7.1"
        assert ok_res["restarting"] is True
        assert "跳过 pip" in ok_res["deps_detail"]
        assert '__version__ = "0.7.1"' in (clone_dir / "src" / "win_mcp_guard" / "__init__.py").read_text(encoding="utf-8")
        assert (clone_dir / "config.local.yaml").read_text(encoding="utf-8") == "# private config\n"
        assert len(restarts) == 1
        assert restarts[0][0]["method"] == "git" and restarts[0][0]["old_head"]
        assert restarts[0][1] == "v0.7.1"
        assert mgr.snapshot()["state"] == "restarting"
    finally:
        bus.close()


def test_archive_zip_extraction_preserves_private_files_and_blocks_zip_slip(tmp_path: Path) -> None:
    repo = tmp_path / "zip_install"
    (repo / "src" / "win_mcp_guard").mkdir(parents=True)
    (repo / "state").mkdir(parents=True)
    (repo / "src" / "win_mcp_guard" / "__init__.py").write_text('__version__ = "0.7.0"\n', encoding="utf-8")
    (repo / "config.local.yaml").write_text("secret_user_setting: keep\n", encoding="utf-8")
    (repo / "state" / "oauth_refresh.json").write_text('{"keep": true}\n', encoding="utf-8")

    # Build safe archive ZIP that also tries to include unmanaged private paths
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("win-mcp-guard-0.7.1/src/win_mcp_guard/__init__.py", '__version__ = "0.7.1"\n')
        zf.writestr("win-mcp-guard-0.7.1/README.md", "# Updated README\n")
        zf.writestr("win-mcp-guard-0.7.1/config.local.yaml", "SHOULD_NOT_OVERWRITE\n")
        zf.writestr("win-mcp-guard-0.7.1/state/oauth_refresh.json", '{"wiped": true}\n')

    backup_dir = repo / "state" / "update_backup" / "test_bak"
    replaced = _safe_extract_managed_zip(buf.getvalue(), repo, backup_dir)
    assert "src/win_mcp_guard/__init__.py" in replaced
    assert "README.md" in replaced
    assert "config.local.yaml" not in replaced
    assert '__version__ = "0.7.1"' in (repo / "src" / "win_mcp_guard" / "__init__.py").read_text(encoding="utf-8")
    assert (repo / "config.local.yaml").read_text(encoding="utf-8") == "secret_user_setting: keep\n"
    assert (repo / "state" / "oauth_refresh.json").read_text(encoding="utf-8") == '{"keep": true}\n'
    assert (backup_dir / "src" / "win_mcp_guard" / "__init__.py").read_text(encoding="utf-8") == '__version__ = "0.7.0"\n'

    # Zip Slip attempt MUST raise ValueError
    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("win-mcp-guard-0.7.1/../evil.txt", "pwned")
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        _safe_extract_managed_zip(evil.getvalue(), repo, repo / "state" / "evil_bak")


@pytest.mark.asyncio
async def test_console_update_endpoints_security_and_ui_presence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    app = create_guard_app(runtime)
    try:
        # 1. Rendered console UI contains update banner and connect-view update controls
        html = render_console_html()
        for elem_id in ("updateBanner", "applyUpdateBtn", "dismissUpdateBtn", "connectCheckUpdateBtn", "connectApplyUpdateBtn"):
            assert f'id="{elem_id}"' in html

        def _fake_check(*, force: bool = False, notify: bool = False) -> dict[str, Any]:
            runtime.updater._latest = ReleaseInfo(
                tag="v9.9.9",
                version="9.9.9",
                title="Future Release",
                notes_summary="Brand new features",
                html_url="https://github.com/Tookiiiii/win-mcp-guard/releases/tag/v9.9.9",
                zipball_url="https://github.com/Tookiiiii/win-mcp-guard/archive/refs/tags/v9.9.9.zip",
            )
            runtime.updater._state = "available"
            return {"ok": True, "update": runtime.updater.snapshot()}

        monkeypatch.setattr(runtime.updater, "check_for_updates", _fake_check)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as client:
            # Proxied / Cloudflare request -> 403
            r_cf = await client.post(
                "/api/local/update/check",
                headers={"cf-ray": "cf-123", "x-guard-local-token": runtime.local_ui_token},
            )
            assert r_cf.status_code == 403

            # Missing local token -> 401
            r_noauth = await client.get("/api/local/update")
            assert r_noauth.status_code == 401

            # Valid local check -> 200 with update_available=True
            hdrs = {"x-guard-local-token": runtime.local_ui_token}
            r_chk = await client.post("/api/local/update/check", headers=hdrs)
            assert r_chk.status_code == 200
            body = r_chk.json()
            assert body["ok"] is True
            assert body["update"]["update_available"] is True
            assert body["guard"]["update"]["latest_tag"] == "v9.9.9"

            # Dismiss marks current version dismissed
            r_dis = await client.post("/api/local/update/dismiss", headers=hdrs)
            assert r_dis.status_code == 200
            assert r_dis.json()["update"]["dismissed"] is True
    finally:
        runtime.updater.stop()
        runtime.toolset.close()
        runtime.tasks.close()
        runtime.event_bus.close()
