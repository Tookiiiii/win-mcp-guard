from __future__ import annotations

from pathlib import Path
from typing import Any

from win_mcp_guard.config import AgentConfig, GuardConfig, ServerConfig


def make_config(
    tmp_path: Path,
    *,
    workspace: Path | None = None,
    oauth: bool = False,
    mode: str = "guarded_workspace",
    task_tools: bool = True,
    console: bool = True,
    **overrides: Any,
) -> GuardConfig:
    ws = workspace or (tmp_path / "workspace")
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig()
    cfg.base_dir = tmp_path
    cfg.agent = AgentConfig(
        task_tools_enabled=task_tools,
        allow_windows_powershell_5_1=True,
        approval_wait_s=0,
    )
    cfg.policy.mode = mode
    cfg.policy.default_workspace = str(ws)
    cfg.server = ServerConfig(console_enabled=console, public_base_url=None, desktop_approval=False)
    cfg.oauth.enabled = oauth
    cfg.oauth.allow_localhost_no_auth = False
    cfg.oauth.owner_password = "test-owner"
    cfg.tunnel.mode = "none"
    for key, value in overrides.items():
        if hasattr(cfg, key):
            setattr(cfg, key, value)
        elif hasattr(cfg.agent, key):
            setattr(cfg.agent, key, value)
        elif hasattr(cfg.policy, key):
            setattr(cfg.policy, key, value)
        elif hasattr(cfg.server, key):
            setattr(cfg.server, key, value)
        else:
            raise AttributeError(key)
    return cfg


def workspace(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir(parents=True, exist_ok=True)
    return path
