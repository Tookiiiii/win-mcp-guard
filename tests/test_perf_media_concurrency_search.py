from __future__ import annotations

import io
import json
import os
import shutil
import sys
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from win_mcp_guard.config import (
    AuditConfig,
    EverythingToolConfig,
    GuardConfig,
    NativeToolsConfig,
    OAuthConfig,
    PolicyConfig,
    RedactorConfig,
    ServerConfig,
)
from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.native_tools import NativeToolsRegistry
from win_mcp_guard.policy import PolicyEngine
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.tools_builtin import BuiltinToolset, _encode_image_for_llm


def _make_cfg(tmp_path: Path, *, mode: str = "turbo") -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18768, console_enabled=False),
        oauth=OAuthConfig(
            enabled=True,
            secrets_file=str(tmp_path / "secrets.local.json"),
            state_dir=str(tmp_path / "state"),
            allow_localhost_no_auth=True,
        ),
        policy=PolicyConfig(mode=mode, default_workspace=str(ws), writable_roots=[str(ws)]),  # type: ignore[arg-type]
        redactor=RedactorConfig(enabled=True, max_response_chars=120_000, inline_spillover_chars=16_000),
        native_tools=NativeToolsConfig(
            enabled=True,
            enable_gui_tools=False,
            enable_browser_tools=False,
            everything=EverythingToolConfig(enabled=True, auto_start_everything=False, fallback_scan_roots=[str(ws)]),
        ),
        audit=AuditConfig(log_path=str(tmp_path / "logs/audit.jsonl")),
    )
    cfg.base_dir = tmp_path
    return cfg, ws


def test_image_compression_and_small_passthrough(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        # 1. 1440x960 realistic rich UI + photo-textured PNG -> JPEG <= 35% of original PNG
        import random

        rng = random.Random(7)
        img = Image.new("RGB", (1440, 960))
        px = img.load()
        for y in range(960):
            for x in range(1440):
                jitter = rng.randint(-18, 18)
                r = max(0, min(255, (x * 220) // 1440 + jitter))
                g = max(0, min(255, (y * 220) // 960 + jitter))
                b = max(0, min(255, ((x ^ y) % 180) + 40 + jitter))
                px[x, y] = (r, g, b)
        draw = ImageDraw.Draw(img)
        for row in range(0, 900, 60):
            draw.rectangle((30, row, 900, row + 40), fill=(24, 30, 44))
            draw.text((40, row + 10), f"WinMCP Guard Benchmark Line {row} - Sample Text", fill=(235, 240, 255))

        png_buf = io.BytesIO()
        img.save(png_buf, format="PNG")
        orig_png = png_buf.getvalue()

        encoded, mime = _encode_image_for_llm(orig_png, max_side=1280, fmt="jpeg", quality=75)
        assert mime == "image/jpeg"
        assert len(encoded) <= len(orig_png) * 0.35, f"JPEG {len(encoded)} not <= 35% of PNG {len(orig_png)}"

        # 2. Small image (<= 300KB and <= max_side) returns untouched original bytes
        small_path = ws / "small_icon.png"
        small_img = Image.new("RGBA", (128, 128), (30, 120, 220, 255))
        small_img.save(small_path, format="PNG")
        small_raw = small_path.read_bytes()

        res_small = tools._image_view({"path": str(small_path)})
        assert res_small.is_error is False
        assert res_small.images[0][1] == "image/png"
        assert res_small.images[0][0] == small_raw

        # 3. Large image is auto-compressed unless original=True
        large_path = ws / "large_screen.png"
        large_path.write_bytes(orig_png)
        res_comp = tools._image_view({"path": str(large_path)})
        assert res_comp.images[0][1] == "image/jpeg"
        assert len(res_comp.images[0][0]) < len(orig_png) * 0.35

        res_orig = tools._image_view({"path": str(large_path), "original": True})
        assert res_orig.images[0][0] == orig_png
    finally:
        tools.close()


def test_file_read_batch_fanout_runs_in_parallel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, ws = _make_cfg(tmp_path)
    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        paths = []
        for i in range(20):
            p = ws / f"f{i}.txt"
            p.write_text(f"hello-{i}\n", encoding="utf-8")
            paths.append(str(p))

        orig_read = tools._read_single_file

        def _slow_read(*args, **kwargs):
            time.sleep(0.05)
            return orig_read(*args, **kwargs)

        monkeypatch.setattr(tools, "_read_single_file", _slow_read)

        t0 = time.perf_counter()
        out = tools._file_read({"paths": paths})
        elapsed = time.perf_counter() - t0
        assert out.is_error is False
        assert out.data["count"] == 20
        assert elapsed < 0.5, f"parallel batch read took {elapsed:.3f}s (serial would be >=1.0s)"
    finally:
        tools.close()


@pytest.mark.asyncio
async def test_jsonrpc_batch_runs_readonly_calls_concurrently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, ws = _make_cfg(tmp_path)
    runtime = GuardRuntime(cfg)
    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    for i in range(6):
        (ws / f"item_{i}.txt").write_text(f"val={i}", encoding="utf-8")

    orig_read = tools._file_read

    def _slow_file_read(args):
        time.sleep(0.08)
        return orig_read(args)

    monkeypatch.setattr(tools, "_file_read", _slow_file_read)
    app = create_standalone_app(runtime, toolset=tools)

    batch_req = [
        {
            "jsonrpc": "2.0",
            "id": i + 1,
            "method": "tools/call",
            "params": {"name": "file_read", "arguments": {"path": f"item_{i}.txt"}},
        }
        for i in range(6)
    ]

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18768") as client:
            t0 = time.perf_counter()
            resp = await client.post("/mcp", json=batch_req)
            elapsed = time.perf_counter() - t0
            assert resp.status_code == 200
            items = resp.json()
            assert [it["id"] for it in items] == [1, 2, 3, 4, 5, 6]
            assert elapsed < 0.35, f"concurrent JSON-RPC batch took {elapsed:.3f}s (serial >= 0.48s)"
    finally:
        tools.close()
        runtime.tasks.close()
        runtime.event_bus.close()


def test_policy_fast_path_slashes_path_resolve_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg, ws = _make_cfg(tmp_path)
    # Build 3 levels x ~10 dirs x 20 files = 600+ entries
    for d1 in range(6):
        p1 = ws / f"pkg_{d1}"
        p1.mkdir()
        for d2 in range(5):
            p2 = p1 / f"mod_{d2}"
            p2.mkdir()
            for f in range(15):
                (p2 / f"src_{f}.py").write_text("pass\n", encoding="utf-8")
    # Also place a forbidden .env file to ensure lexical check still blocks it
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")

    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        resolve_calls = 0
        orig_resolve = Path.resolve

        def _counting_resolve(self, strict=False):
            nonlocal resolve_calls
            resolve_calls += 1
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", _counting_resolve)
        out = tools._file_tree({"cwd": str(ws), "depth": 4, "max_entries": 1000})
        assert out.is_error is False
        assert ".env" not in out.data["tree"]
        assert "src_0.py" in out.data["tree"]
        # Previously ~1000+ resolve() calls; fast path should keep it tiny (< 25)
        assert resolve_calls < 25, f"expected <25 Path.resolve calls, got {resolve_calls}"
    finally:
        tools.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Symlink creation requires elevated privilege on standard Windows")
def test_policy_fast_path_still_catches_forbidden_symlink(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path)
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "id_rsa").write_text("KEY", encoding="utf-8")
    os.symlink(ssh_dir, ws / "harmless_link")

    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        out = tools._file_tree({"cwd": str(ws), "depth": 3, "max_entries": 100})
        assert "harmless_link" not in out.data["tree"]
    finally:
        tools.close()


def test_streaming_ripgrep_early_stop_files_only_and_grouping(tmp_path: Path) -> None:
    if not shutil.which("rg"):
        pytest.skip("ripgrep (rg) not installed")
    cfg, ws = _make_cfg(tmp_path)
    for i in range(400):
        (ws / f"doc_{i:04d}.txt").write_text(f"alpha\nMATCH_TOKEN_XYZ line {i}\nMATCH_TOKEN_XYZ second {i}\n", encoding="utf-8")

    policy = PolicyEngine(cfg.policy)
    tools = BuiltinToolset(cfg, policy, NativeToolsRegistry(cfg, policy))
    try:
        t0 = time.perf_counter()
        out = tools._file_grep({"cwd": str(ws), "query": "MATCH_TOKEN_XYZ", "max_results": 10})
        elapsed = time.perf_counter() - t0
        assert out.is_error is False
        assert out.data["engine"] == "ripgrep"
        assert out.data["count"] == 10
        assert out.data["truncated"] is True
        assert "files" in out.data
        assert elapsed < 1.5

        out_files = tools._file_grep({"cwd": str(ws), "query": "MATCH_TOKEN_XYZ", "files_only": True, "max_results": 8})
        assert out_files.is_error is False
        assert out_files.data["count"] == 8
        assert out_files.data["truncated"] is True

        out_flat = tools._file_grep({"cwd": str(ws), "query": "MATCH_TOKEN_XYZ", "flat": True, "max_results": 5})
        assert out_flat.is_error is False
        assert len(out_flat.data["matches"]) == 5
    finally:
        tools.close()
