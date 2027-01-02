from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import RedactorConfig


@dataclass(frozen=True)
class RedactionReport:
    redacted_count: int
    matched_rules: tuple[str, ...]
    truncated: bool = False


# (rule_name, compiled_pattern, literal_anchors, case_insensitive_anchor)
_BUILTIN_SECRET_PATTERNS: list[tuple[str, re.Pattern[str], tuple[str, ...], bool]] = [
    (
        "PRIVATE_KEY",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----(?:(?!-----BEGIN )[\s\S]){20,16384}?-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----"
        ),
        ("-----BEGIN",),
        False,
    ),
    (
        "JWT_TOKEN",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        ("eyJ",),
        False,
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b|\bgithub_pat_[A-Za-z0-9_]{30,}\b"),
        ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"),
        False,
    ),
    (
        "GOOGLE_API_KEY",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z\-_]{35}(?![A-Za-z0-9_-])"),
        ("AIza",),
        False,
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("AKIA", "ASIA"),
        False,
    ),
    (
        "OPENAI_OR_ANTHROPIC_KEY",
        re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
        ("sk-",),
        False,
    ),
    (
        "SLACK_TOKEN",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{15,}\b"),
        ("xox",),
        False,
    ),
    (
        "WMG_REFRESH_TOKEN",
        re.compile(r"(?<![A-Za-z0-9_-])wmg_rt_[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
        ("wmg_rt_",),
        False,
    ),
    (
        "BEARER_OR_CF_TOKEN",
        re.compile(
            r"(?i)((?:CLOUDFLARE_TUNNEL_TOKEN[\"']?[ \t]*[:=][ \t]*['\"]?|Authorization[\"']?[ \t]*[:=][ \t]*['\"]?Bearer[ \t]+))([A-Za-z0-9._~+/=-]{20,})"
        ),
        ("cloudflare_tunnel_token", "bearer "),
        True,
    ),
    (
        "KV_SECRET",
        re.compile(
            r"(?i)((?:oauth_jwt_secret|oauth_admin_pin|client_secret|aws_secret_access_key|secret_access_key|db_password|password|passwd|api_key|access_token|refresh_token|private_key)[\"']?[ \t]*[:=][ \t]*[\"']?)([^\s\"',}\r\n]{6,})"
        ),
        (
            "oauth_jwt_secret",
            "oauth_admin_pin",
            "client_secret",
            "secret_access_key",
            "password",
            "passwd",
            "api_key",
            "access_token",
            "refresh_token",
            "private_key",
        ),
        True,
    ),
]

_SENSITIVE_KV_KEYS = frozenset({
    "oauth_jwt_secret",
    "oauth_admin_pin",
    "client_secret",
    "aws_secret_access_key",
    "secret_access_key",
    "db_password",
    "password",
    "passwd",
    "api_key",
    "access_token",
    "refresh_token",
    "private_key",
})
_CF_TOKEN_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{20,}$")
_BEARER_HEADER_VALUE_RE = re.compile(r"(?i)^(Bearer[ \t]+)([A-Za-z0-9._~+/=-]{20,})$")
_KV_VALUE_RE = re.compile(r"^[^\s\"',}]{6,}$")


class SecretRedactor:
    """Outbound secret redaction shield & oversized-payload guard."""

    def __init__(self, config: RedactorConfig, base_dir: Path | None = None):
        self._config = config
        self._base_dir = base_dir or Path.cwd()
        self._lock = threading.Lock()
        self._exact_state: tuple[tuple[str, ...], re.Pattern[str] | None] = ((), None)
        self._load_secret_files()

    @staticmethod
    def _compile_exact_state(secrets_iter: Any) -> tuple[tuple[str, ...], re.Pattern[str] | None]:
        ordered = tuple(sorted(set(secrets_iter), key=len, reverse=True))
        pattern = re.compile("|".join(re.escape(s) for s in ordered)) if ordered else None
        return ordered, pattern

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
        with self._lock:
            self._exact_state = self._compile_exact_state(secrets_found)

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
        if len(cleaned) < 6:
            return
        with self._lock:
            current_secrets, _ = self._exact_state
            if cleaned not in current_secrets:
                self._exact_state = self._compile_exact_state((*current_secrets, cleaned))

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
        # Atomic snapshot prevents lock-free list.sort() races from skipping redaction.
        exact_secrets, exact_re = self._exact_state
        if exact_re is not None and any(secret in result for secret in exact_secrets):
            result, n_exact = exact_re.subn("[REDACTED:LOCAL_SECRET]", result)
            if n_exact:
                count += n_exact
                matched.append("LOCAL_SECRET")

        # 2. Built-in regex secret detectors with fast C literal-anchor pre-filtering
        lowered: str | None = None
        for rule_name, pattern, anchors, ci in _BUILTIN_SECRET_PATTERNS:
            if ci:
                if lowered is None:
                    lowered = result.lower()
                hay = lowered
            else:
                hay = result

            if not any(anchor in hay for anchor in anchors):
                continue

            if pattern.groups >= 2:
                def _repl_kv(match: re.Match[str], rname: str = rule_name) -> str:
                    nonlocal count
                    count += 1
                    if rname not in matched:
                        matched.append(rname)
                    return f"{match.group(1)}[REDACTED:{rname}]"

                new_result = pattern.sub(_repl_kv, result)
            else:
                def _repl_full(_match: re.Match[str], rname: str = rule_name) -> str:
                    nonlocal count
                    count += 1
                    if rname not in matched:
                        matched.append(rname)
                    return f"[REDACTED:{rname}]"

                new_result = pattern.sub(_repl_full, result)

            if new_result is not result:
                result = new_result
                lowered = None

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

        def _add_rule(rule: str) -> None:
            if rule not in all_rules:
                all_rules.append(rule)

        def _walk(node: Any) -> Any:
            nonlocal total_count, any_truncated
            if isinstance(node, str):
                scrubbed, rep = self.scrub_text(node, truncate=truncate)
                total_count += rep.redacted_count
                any_truncated = any_truncated or rep.truncated
                for rule in rep.matched_rules:
                    _add_rule(rule)
                return scrubbed
            if isinstance(node, list):
                return [_walk(item) for item in node]
            if isinstance(node, dict):
                out: dict[Any, Any] = {}
                for k, v in node.items():
                    new_k = _walk(k) if isinstance(k, str) else k
                    new_v = _walk(v)
                    # Guard structured key-value pairs like {"api_key": "secret123456"} that
                    # previously relied on a post-json.dumps full-text scrub pass.
                    if isinstance(k, str) and isinstance(new_v, str) and "[REDACTED:" not in new_v:
                        k_low = k.strip().casefold()
                        val_stripped = new_v.strip()
                        if k_low == "cloudflare_tunnel_token" and _CF_TOKEN_VALUE_RE.fullmatch(val_stripped):
                            new_v = "[REDACTED:BEARER_OR_CF_TOKEN]"
                            total_count += 1
                            _add_rule("BEARER_OR_CF_TOKEN")
                        elif k_low == "authorization":
                            m_bearer = _BEARER_HEADER_VALUE_RE.fullmatch(val_stripped)
                            if m_bearer:
                                new_v = f"{m_bearer.group(1)}[REDACTED:BEARER_OR_CF_TOKEN]"
                                total_count += 1
                                _add_rule("BEARER_OR_CF_TOKEN")
                        elif k_low in _SENSITIVE_KV_KEYS and _KV_VALUE_RE.fullmatch(val_stripped):
                            new_v = "[REDACTED:KV_SECRET]"
                            total_count += 1
                            _add_rule("KV_SECRET")
                    out[new_k] = new_v
                return out
            return node

        cleaned = _walk(obj)
        return cleaned, RedactionReport(total_count, tuple(all_rules), any_truncated)
