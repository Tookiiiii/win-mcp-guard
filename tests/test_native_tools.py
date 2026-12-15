from __future__ import annotations

from pathlib import Path

from win_mcp_guard.config import EverythingToolConfig, GuardConfig, PolicyConfig
from win_mcp_guard.everything import EverythingClient
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine


def test_everything_filters_forbidden_files_in_fallback(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "good_report.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "secrets.json").write_text("{}", encoding="utf-8")
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "good_report_key").write_text("k", encoding="utf-8")

    pe = PolicyEngine(PolicyConfig(default_workspace=str(tmp_path), writable_roots=[str(tmp_path)]))
    ec = EverythingClient(
        EverythingToolConfig(
            enabled=True,
            es_path=None,
            everything_exe_path=None,
            auto_start_everything=False,
            fallback_scan_roots=[str(tmp_path)],
        ),
        pe,
    )
    # Isolate fallback test even when live Everything.exe / es.exe is running on the host
    monkeypatch.setattr(ec, "_query_es_cli", lambda *a, **kw: None)
    monkeypatch.setattr(ec, "_ensure_everything_running", lambda: False)
    res = ec.search(query="good_report", max_results=20)
    assert res["ok"] is True
    paths = [item["path"] for item in res["results"]]
    assert any(p.endswith("good_report.txt") for p in paths)
    assert not any(".ssh" in p for p in paths)

    res_sec = ec.search(query="secrets.json", max_results=20)
    assert res_sec["count"] == 0

    # Refuses scoping directly inside forbidden directory
    res_scoped = ec.search(query="key", path_prefix=str(ssh_dir))
    assert res_scoped["ok"] is False


def test_native_tools_registry_schemas(tmp_path: Path) -> None:
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    pe = PolicyEngine(cfg.policy)
    reg = NativeToolsRegistry(cfg, pe)
    names = [s["name"] for s in reg.enabled_tool_schemas()]
    assert names == ["everything_search", "desktop_notify", "machine_profile"]
