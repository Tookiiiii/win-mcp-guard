from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from win_mcp_guard.config import (
    load_config,
    normalize_public_base_url,
    save_tunnel_config,
)


def test_normalize_public_base_url() -> None:
    assert normalize_public_base_url(None) is None
    assert normalize_public_base_url("   ") is None
    assert normalize_public_base_url("https://example.com/") == "https://example.com"
    assert normalize_public_base_url("https://u-demo.gemini-bridge.bar/mcp") == "https://u-demo.gemini-bridge.bar"
    assert normalize_public_base_url("https://u-demo.gemini-bridge.bar/sub/mcp/") == "https://u-demo.gemini-bridge.bar/sub"
    with pytest.raises(ValueError):
        normalize_public_base_url("ftp://example.com")
    with pytest.raises(ValueError):
        normalize_public_base_url("example.com")


def test_save_tunnel_config_never_overwrites_example(tmp_path: Path) -> None:
    example = tmp_path / "config.example.yaml"
    example.write_text(
        yaml.safe_dump({"server": {"public_base_url": None}, "tunnel": {"mode": "quick"}}),
        encoding="utf-8",
    )
    cfg = load_config(example)
    saved = save_tunnel_config(
        cfg,
        mode="none",
        public_base_url="https://u-demo.gemini-bridge.bar/mcp",
    )
    assert saved["mode"] == "none"
    assert saved["public_base_url"] == "https://u-demo.gemini-bridge.bar"
    assert saved["config_file"] == "config.local.yaml"
    assert saved["restart_required"] is True

    # Example remains untouched
    ex_data = yaml.safe_load(example.read_text(encoding="utf-8"))
    assert ex_data["tunnel"]["mode"] == "quick"
    assert ex_data["server"]["public_base_url"] is None

    # Local file updated cleanly
    local = tmp_path / "config.local.yaml"
    assert local.exists()
    loc_data = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert loc_data["tunnel"]["mode"] == "none"
    assert loc_data["server"]["public_base_url"] == "https://u-demo.gemini-bridge.bar"


def test_save_tunnel_config_validation_and_quick_reset(tmp_path: Path) -> None:
    target = tmp_path / "custom.yaml"
    target.write_text(
        yaml.safe_dump({"server": {"public_base_url": None}, "tunnel": {"mode": "quick"}}),
        encoding="utf-8",
    )
    cfg = load_config(target)

    with pytest.raises(ValueError):
        save_tunnel_config(cfg, mode="invalid")
    with pytest.raises(ValueError):
        save_tunnel_config(cfg, mode="named", public_base_url="")
    with pytest.raises(ValueError):
        save_tunnel_config(cfg, mode="none", public_base_url="")

    saved_named = save_tunnel_config(
        cfg,
        mode="named",
        public_base_url="https://mcp.example.com/",
        cloudflared_config="C:/cf/config.yml",
    )
    assert saved_named["mode"] == "named"
    assert saved_named["public_base_url"] == "https://mcp.example.com"
    assert saved_named["cloudflared_config"] == "C:/cf/config.yml"

    cfg2 = load_config(target)
    saved_quick = save_tunnel_config(cfg2, mode="quick", public_base_url="https://mcp.example.com")
    assert saved_quick["mode"] == "quick"
    assert saved_quick["public_base_url"] is None
