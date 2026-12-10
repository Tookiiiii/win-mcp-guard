from __future__ import annotations

import pytest

from tests.platform.fs import make_config
from win_mcp_guard.tunnel import TunnelManager

pytestmark = pytest.mark.core


def test_none_syncs_public_url_without_process(tmp_path):
    cfg = make_config(tmp_path)
    cfg.tunnel.mode = "none"
    cfg.tunnel.public_base_url = "https://guard.example"
    manager = TunnelManager(cfg)
    assert manager.start() == "https://guard.example"
    assert cfg.server.public_base_url == "https://guard.example"
    assert manager.process is None


def test_quick_and_named_fail_closed_without_cloudflared(tmp_path):
    cfg = make_config(tmp_path)
    cfg.tunnel.mode = "quick"
    manager = TunnelManager(cfg)
    manager._cloudflared = lambda: None
    assert manager.start() is None
    assert "cloudflared.exe not found" in manager.last_error
    assert manager.process is None


def test_named_requires_config_and_public_url(tmp_path):
    cfg = make_config(tmp_path)
    cfg.tunnel.mode = "named"
    manager = TunnelManager(cfg)
    manager._cloudflared = lambda: "cloudflared.exe"
    assert manager.start() is None
    assert "requires tunnel.cloudflared_config" in manager.last_error
    cfg.tunnel.cloudflared_config = "missing.yml"
    assert manager.start() is None
    assert "named tunnel config not found" in manager.last_error


def test_proxy_none_does_not_force_named(tmp_path):
    cfg = make_config(tmp_path)
    cfg.server.mode = "proxy"
    cfg.tunnel.mode = "none"
    cfg.tunnel.public_base_url = "https://gateway.example"
    manager = TunnelManager(cfg)
    assert manager.start() == "https://gateway.example"
    assert manager.process is None
