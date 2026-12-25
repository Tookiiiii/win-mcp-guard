from __future__ import annotations

import asyncio
import json
import random
import re
import string
import time
from pathlib import Path

import httpx
import pytest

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
from win_mcp_guard.proxy import GuardRuntime
from win_mcp_guard.redactor import RedactionReport, SecretRedactor
from win_mcp_guard.tools_builtin import BuiltinToolset, ToolOutput


def _make_cfg(tmp_path: Path, *, mode: str = "turbo") -> tuple[GuardConfig, Path]:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    cfg = GuardConfig(
        server=ServerConfig(mode="standalone", listen_host="127.0.0.1", listen_port=18766, console_enabled=True),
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

_LEGACY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{20,}?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("JWT_TOKEN", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z\-_]{35}(?![A-Za-z0-9_-])")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("OPENAI_OR_ANTHROPIC_KEY", re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b")),
    ("BEARER_OR_CF_TOKEN", re.compile(r"(?i)(CLOUDFLARE_TUNNEL_TOKEN\s*[:=]\s*['\"]?)([A-Za-z0-9._=-]{20,})")),
    (
        "KV_SECRET",
        re.compile(
            r"(?i)((?:oauth_jwt_secret|oauth_admin_pin|client_secret|api_key|access_token|refresh_token|private_key)\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]{6,})"
        ),
    ),
]


def _legacy_scrub_text(text: str, exact_secrets: list[str]) -> tuple[str, RedactionReport]:
    result = text
    count = 0
    matched: list[str] = []
    for secret in sorted(exact_secrets, key=len, reverse=True):
        if secret in result:
            occ = result.count(secret)
            result = result.replace(secret, "[REDACTED:LOCAL_SECRET]")
            count += occ
            if "LOCAL_SECRET" not in matched:
                matched.append("LOCAL_SECRET")
    for rule_name, pattern in _LEGACY_PATTERNS:
        if pattern.groups >= 2:
            def _repl_kv(match: re.Match[str], rname: str = rule_name) -> str:
                nonlocal count
                count += 1
                if rname not in matched:
                    matched.append(rname)
                return f"{match.group(1)}[REDACTED:{rname}]"

            result = pattern.sub(_repl_kv, result)
        else:
            def _repl_full(_match: re.Match[str], rname: str = rule_name) -> str:
                nonlocal count
                count += 1
                if rname not in matched:
                    matched.append(rname)
                return f"[REDACTED:{rname}]"

            result = pattern.sub(_repl_full, result)
    return result, RedactionReport(count, tuple(matched), False)


def _fake_tokens(rng: random.Random) -> list[str]:
    def rstr(chars: str, n: int) -> str:
        return "".join(rng.choices(chars, k=n))

    alnum = string.ascii_letters + string.digits
    return [
        "gh" + "p_" + rstr(alnum, 24),
        "github_" + "pat_" + rstr(alnum + "_", 34),
        "AI" + "za" + rstr(alnum + "-_", 35),
        "AK" + "IA" + rstr(string.ascii_uppercase + string.digits, 16),
        "sk-" + "proj-" + rstr(alnum + "_-", 24),
        "xo" + "xb-" + rstr(string.digits + "-", 18),
        "ey" + "J" + rstr(alnum + "_-", 14) + ".ey" + "J" + rstr(alnum + "_-", 14) + "." + rstr(alnum + "_-", 14),
        "CLOUDFLARE_TUNNEL_" + "TOKEN=" + rstr(alnum + "._=-", 24),
        "Api_" + "Key: " + rstr(alnum, 12),
        "-----BEGIN RSA PRIVATE KEY-----\n" + rstr(alnum, 32) + "\n-----END RSA PRIVATE KEY-----",
    ]


def test_scrub_equivalence_random_corpus() -> None:
    rng = random.Random(12345)
    exact = [
        "SuperSecretPin_001",
        "ExactLocalToken_ABC987654",
        "ExactLocalToken_ABC987654_LONG_SUFFIX",
    ]
    redactor = SecretRedactor(RedactorConfig(enabled=True))
    for s in exact:
        redactor.add_exact_secret(s)

    for _ in range(200):
        parts = [
            f"log line {rng.randint(1, 999)} 中文内容 path=C:\\Users\\a\\b.py",
            "status=ok value=42",
        ]
        if rng.random() < 0.7:
            parts.extend(rng.sample(_fake_tokens(rng), k=rng.randint(1, 3)))
        if rng.random() < 0.4:
            parts.append(rng.choice(exact))
        rng.shuffle(parts)
        sample = "\n".join(parts)

        new_out, new_rep = redactor.scrub_text(sample, truncate=False)
        old_out, old_rep = _legacy_scrub_text(sample, exact)
        assert new_out == old_out
        assert new_rep.redacted_count == old_rep.redacted_count
        assert set(new_rep.matched_rules) == set(old_rep.matched_rules)


def test_exact_secret_substring_priority() -> None:
    redactor = SecretRedactor(RedactorConfig(enabled=True))
    short_s = "abcdefXYZ123"
    long_s = "abcdefXYZ123_long_tail"
    redactor.add_exact_secret(short_s)
    redactor.add_exact_secret(long_s)

    out, rep = redactor.scrub_text(f"a={long_s} b={short_s}", truncate=False)
    assert out == "a=[REDACTED:LOCAL_SECRET] b=[REDACTED:LOCAL_SECRET]"
    assert rep.redacted_count == 2
    assert "LOCAL_SECRET" in rep.matched_rules
    assert "_long_tail" not in out


def test_dict_keys_and_structured_kv_values_are_scrubbed() -> None:
    redactor = SecretRedactor(RedactorConfig(enabled=True))
    gh_tok = "gh" + "p_" + "1234567890abcdefghij123456"
    payload = {
        gh_tok: "some_value",
        "api_key": "plainStructuredSecret999",
        "CLOUDFLARE_TUNNEL_TOKEN": "cf_structured_token_value_123456",
        "safe_key": "hello",
        "nested": [{"refresh_token": "tok_nested_secret_777"}],
    }
    cleaned, rep = redactor.scrub_json(payload, truncate=False)
    assert "[REDACTED:GITHUB_TOKEN]" in cleaned
    assert gh_tok not in cleaned
    assert cleaned["api_key"] == "[REDACTED:KV_SECRET]"
    assert cleaned["CLOUDFLARE_TUNNEL_TOKEN"] == "[REDACTED:BEARER_OR_CF_TOKEN]"
    assert cleaned["nested"][0]["refresh_token"] == "[REDACTED:KV_SECRET]"
    assert cleaned["safe_key"] == "hello"
    assert rep.redacted_count == 4


def test_scrub_2mb_plain_log_fast() -> None:
    redactor = SecretRedactor(RedactorConfig(enabled=True))
    for i in range(8):
        redactor.add_exact_secret(f"LocalSecretTokenValue_{i:02d}_" + ("Z" * 16))
    line = "2026-12-14 INFO normal log line C:\\Users\\x\\proj\\file.py value=12345 ok\n"
    data = {"ok": True, "stdout": line * (2_000_000 // len(line)), "stderr": ""}

    t0 = time.perf_counter()
    cleaned, rep = redactor.scrub_json(data, truncate=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert rep.redacted_count == 0
    assert cleaned["ok"] is True
    assert elapsed_ms < 150.0, f"scrub_json 2MB took {elapsed_ms:.1f}ms (expected < 150ms)"


@pytest.mark.asyncio
async def test_event_loop_not_blocked_by_large_output(tmp_path: Path) -> None:
    cfg, ws = _make_cfg(tmp_path, mode="turbo")
    runtime = GuardRuntime(cfg)
    line = "2026-12-14 INFO big output line C:\\Users\\x\\proj\\file.py value=12345 ok\n"
    big_stdout = line * (2_000_000 // len(line))

    orig_call = BuiltinToolset.call

    async def _fake_call(self, tool_name, arguments):
        if tool_name == "file_list":
            return ToolOutput({"ok": True, "stdout": big_stdout, "stderr": ""})
        return await orig_call(self, tool_name, arguments)

    tools = BuiltinToolset(cfg, runtime.policy, runtime.native_tools)
    tools.call = _fake_call.__get__(tools, BuiltinToolset)  # type: ignore[method-assign]
    app = create_standalone_app(runtime, toolset=tools)

    gaps: list[float] = []
    stop = asyncio.Event()

    async def _ticker() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append((now - last) * 1000.0)
            last = now

    tick_task = asyncio.create_task(_ticker())
    await asyncio.sleep(0.025)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18766") as client:
            r = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "file_list", "arguments": {"path": str(ws)}},
                },
            )
            assert r.status_code == 200
            text = r.json()["result"]["content"][0]["text"]
            assert "WinMCP Guard Context Saver" in text
    finally:
        stop.set()
        await tick_task
        runtime.tasks.close()
        runtime.event_bus.close()

    assert gaps, "ticker did not run"
    assert max(gaps) < 200.0, f"event loop stalled for {max(gaps):.1f}ms"
