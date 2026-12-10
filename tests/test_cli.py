from __future__ import annotations

from argparse import Namespace

import pytest

from win_mcp_guard.cli import _cmd_check

pytestmark = pytest.mark.core


def test_check_does_not_create_runtime_state(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(
        "policy:\n  default_workspace: .\nserver:\n  console_enabled: true\noauth:\n  enabled: false\n",
        encoding="utf-8",
    )
    assert _cmd_check(Namespace(config=str(config))) == 0
    assert not (tmp_path / "state").exists()
    assert not (tmp_path / ".winmcp-spill").exists()
