from __future__ import annotations

import base64
import hashlib
import re

import httpx
import pytest

from win_mcp_guard.mcp_server import create_standalone_app
from win_mcp_guard.oauth import OAuthServer
from win_mcp_guard.runtime import GuardRuntime
from win_mcp_guard.runtime import GuardRuntime
from tests.platform.fs import make_config

pytestmark = pytest.mark.core


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def test_revoke_ignores_unsigned_or_unknown_tokens(tmp_path):
    cfg = make_config(tmp_path, oauth=True)
    runtime = GuardRuntime(cfg)
    server = OAuthServer(cfg, event_bus=runtime.event_bus, redactor=runtime.redactor)
    server._revoke_raw_token("not-a-signed-token")
    assert server._revoked_access == {}


async def test_oauth_code_refresh_and_revoke(tmp_path):
    cfg = make_config(tmp_path, oauth=True)
    cfg.server.public_base_url = "http://testserver"
    runtime = GuardRuntime(cfg)
    app = create_standalone_app(runtime)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers={"host": "127.0.0.1:8765"}) as client:
        head = await client.head("/mcp")
        assert head.status_code == 401
        assert "www-authenticate" in head.headers

        meta = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert meta["scopes_supported"] == ["agent"]
        registered = await client.post(
            "/register",
            json={"client_name": "test", "redirect_uris": ["http://127.0.0.1:9999/callback"]},
        )
        assert registered.status_code == 201
        client_id = registered.json()["client_id"]
        verifier = "a" * 50
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": "http://127.0.0.1:9999/callback",
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
            "state": "state-1",
            "resource": "http://testserver",
        }
        page = await client.get("/authorize", params=params)
        assert page.status_code == 200
        wrong = await client.post("/authorize", data={**params, "pin": "wrong-owner"}, follow_redirects=False)
        assert wrong.status_code == 401
        approved = await client.post("/authorize", data={**params, "pin": "test-owner"}, follow_redirects=False)
        assert approved.status_code == 302
        location = approved.headers["location"]
        assert "state=state-1" in location
        code = re.search(r"code=([^&]+)", location).group(1)
        token = await client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:9999/callback",
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200, token.text
        access = token.json()["access_token"]
        refresh = token.json()["refresh_token"]
        refresh_file = cfg.resolve_local_path(cfg.oauth.state_dir) / "oauth_refresh.json"
        assert refresh not in refresh_file.read_text(encoding="utf-8")
        headers = {"authorization": "Bearer " + access, "content-type": "application/json", "accept": "application/json", "mcp-protocol-version": "2025-11-25"}
        initialized = await client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
        assert initialized.status_code == 200
        first = await client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
        second = await client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
        assert first.status_code == second.status_code == 200
        assert first.json()["refresh_token"] == second.json()["refresh_token"]
        assert (await client.post("/revoke", data={"token": refresh, "token_type_hint": "access_token"})).status_code == 200
        replay = await client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
        assert replay.status_code == 400
        assert (await client.post("/revoke", data={"token": access})).status_code == 200
        revoked_file = cfg.resolve_local_path(cfg.oauth.state_dir) / "oauth_revoked.json"
        assert access not in revoked_file.read_text(encoding="utf-8")
        assert (await client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "ping"})).status_code == 401

    restarted = GuardRuntime(cfg)
    restarted_app = create_standalone_app(restarted)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted_app), base_url="http://testserver", headers={"host": "127.0.0.1:8765"}) as client:
        replay = await client.post(
            "/mcp",
            headers={**headers, "authorization": "Bearer " + access},
            json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        )
        assert replay.status_code == 401
