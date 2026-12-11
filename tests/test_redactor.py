from __future__ import annotations

import json
from pathlib import Path

from win_mcp_guard.config import RedactorConfig
from win_mcp_guard.redactor import SecretRedactor


def test_redactor_scrubs_builtin_and_exact_secrets(tmp_path: Path) -> None:
    sec_file = tmp_path / "secrets.json"
    sec_file.write_text(
        json.dumps({"oauth_admin_pin": "SuperSecretPin9988", "oauth_jwt_secret": "jwt_secret_value_abcdef1234567890"}),
        encoding="utf-8",
    )
    redactor = SecretRedactor(
        RedactorConfig(enabled=True, max_response_chars=5000, secret_files=[str(sec_file)]),
        base_dir=tmp_path,
    )

    fake_gh = "ghp_" + "1234567890abcdefghij1234567890abcd"
    fake_google = "AIza" + "SyDummyKeyValue1234567890abcdefghij"
    fake_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiJ0ZXN0MTIzNDU2Nzg5MCJ9."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    sample = (
        "pin=SuperSecretPin9988\n"
        f"gh={fake_gh}\n"
        f"google={fake_google}\n"
        f"jwt={fake_jwt}\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC\n-----END PRIVATE KEY-----"
    )
    cleaned, rep = redactor.scrub_text(sample)

    assert "SuperSecretPin9988" not in cleaned
    assert "ghp_1234567890" not in cleaned
    assert "AIzaSyDummyKeyValue" not in cleaned
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned
    assert "MIIEvQIBADANBgkqhki" not in cleaned
    assert rep.redacted_count >= 5
    assert "LOCAL_SECRET" in rep.matched_rules
    assert "PRIVATE_KEY" in rep.matched_rules


def test_redactor_truncates_oversized_text() -> None:
    redactor = SecretRedactor(RedactorConfig(enabled=True, max_response_chars=400))
    huge = "A" * 2000
    cleaned, rep = redactor.scrub_text(huge)
    assert rep.truncated is True
    assert len(cleaned) <= 460
    assert "WinMCP Guard truncated" in cleaned
