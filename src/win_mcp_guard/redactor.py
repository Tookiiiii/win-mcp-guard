from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import RedactorConfig


@dataclass(frozen=True)
class RedactionReport:
    redacted_count: int
    matched_rules: tuple[str, ...]
    truncated: bool = False


_BUILTIN_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{20,}?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    ("JWT_TOKEN", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("GITHUB_TOKEN", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b")),
    ("GOOGLE_API_KEY", re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b")),
    ("AWS_ACCESS_KEY", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("OPENAI_OR_ANTHROPIC_KEY", re.compile(r"\bsk-(?:proj-|ant-[a-z0-9-]+-)?[A-Za-z0-9_-]{20,}\b")),
    ("SLACK_TOKEN", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b")),
    (
        "BEARER_OR_CF_TOKEN",
        re.compile(r"(?i)(CLOUDFLARE_TUNNEL_TOKEN\s*[:=]\s*['\"]?)([A-Za-z0-9._=-]{20,})"),
    ),
    (
        "KV_SECRET",
        re.compile(
            r"(?i)((?:oauth_jwt_secret|oauth_admin_pin|client_secret|api_key|access_token|refresh_token|private_key)\s*[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]{6,})"
        ),
    ),
]


class SecretRedactor:
    """Outbound secret redaction shield & oversized-payload guard."""

    def __init__(self, config: RedactorConfig, base_dir: Path | None = None):
        self._config = config
        self._base_dir = base_dir or Path.cwd()
        self._exact_secrets: list[str] = []
        self._load_secret_files()

    def _load_secret_files(self) -> None:
        secrets_found: set[str] = set()
        for raw in self._config.secret_files:
            path = Path(raw)
            if not path.is_absolute():
                path = (self._base_dir / path).resolve()
            if not path.exists() or not path.is_file():
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if path.suffix.lower() == ".json":
                try:
                    parsed = json.loads(content)
                    self._collect_json_strings(parsed, secrets_found)
                except json.JSONDecodeError:
                    pass
            else:
                for line in content.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if "=" in line:
                        _, val = line.split("=", 1)
                        val = val.strip().strip("\"'")
                        if len(val) >= 6:
                            secrets_found.add(val)
                    elif len(line) >= 16:
                        secrets_found.add(line)

        # Longest first so partial substrings don't shadow full secrets
        self._exact_secrets = sorted(secrets_found, key=len, reverse=True)

    def _collect_json_strings(self, obj: Any, bucket: set[str]) -> None:
        if isinstance(obj, dict):
            for value in obj.values():
                self._collect_json_strings(value, bucket)
        elif isinstance(obj, list):
            for item in obj:
                self._collect_json_strings(item, bucket)
        elif isinstance(obj, str) and len(obj.strip()) >= 6:
            bucket.add(obj.strip())

    def add_exact_secret(self, secret: str) -> None:
        cleaned = secret.strip()
        if len(cleaned) >= 6 and cleaned not in self._exact_secrets:
            self._exact_secrets.append(cleaned)
            self._exact_secrets.sort(key=len, reverse=True)

    def truncate_text(self, text: str, limit: int | None = None) -> tuple[str, bool]:
        """Truncate oversized text (head + tail) to protect remote chat context windows."""
        cap = self._config.max_response_chars if limit is None else limit
        if cap <= 0 or len(text) <= cap:
            return text, False
        head_len = int(cap * 0.7)
        tail_len = max(0, cap - head_len - 160)
        omitted = len(text) - head_len - tail_len
        trimmed = (
            text[:head_len]
            + f"\n\n... [WinMCP Guard truncated {omitted} chars to protect Gemini context window] ...\n\n"
            + (text[-tail_len:] if tail_len > 0 else "")
        )
        return trimmed, True

    def scrub_text(self, text: str, *, truncate: bool = True) -> tuple[str, RedactionReport]:
        if not self._config.enabled or not text:
            return text, RedactionReport(0, (), False)

        result = text
        count = 0
        matched: list[str] = []

        # 1. Exact local secrets loaded from secret_files
        for secret in self._exact_secrets:
            if secret in result:
                occurrences = result.count(secret)
                result = result.replace(secret, "[REDACTED:LOCAL_SECRET]")
                count += occurrences
                if "LOCAL_SECRET" not in matched:
                    matched.append("LOCAL_SECRET")

        # 2. Built-in regex secret detectors
        for rule_name, pattern in _BUILTIN_SECRET_PATTERNS:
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

        # 3. Context-bloat truncation guard for Gemini Web (skipped when caller spills full output first)
        truncated = False
        if truncate:
            result, truncated = self.truncate_text(result)

        return result, RedactionReport(count, tuple(matched), truncated)

    def scrub_json(self, obj: Any, *, truncate: bool = True) -> tuple[Any, RedactionReport]:
        if not self._config.enabled:
            return obj, RedactionReport(0, (), False)

        total_count = 0
        all_rules: list[str] = []
        any_truncated = False

        def _walk(node: Any) -> Any:
            nonlocal total_count, any_truncated
            if isinstance(node, str):
                scrubbed, rep = self.scrub_text(node, truncate=truncate)
                total_count += rep.redacted_count
                any_truncated = any_truncated or rep.truncated
                for rule in rep.matched_rules:
                    if rule not in all_rules:
                        all_rules.append(rule)
                return scrubbed
            if isinstance(node, list):
                return [_walk(item) for item in node]
            if isinstance(node, dict):
                return {k: _walk(v) for k, v in node.items()}
            return node

        cleaned = _walk(obj)
        return cleaned, RedactionReport(total_count, tuple(all_rules), any_truncated)
