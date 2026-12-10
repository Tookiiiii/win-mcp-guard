from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

AgentMode = Literal["turbo", "guarded_workspace", "strict_readonly", "approval_all"]
ServerMode = Literal["standalone", "proxy"]
PolicyEffect = Literal["allow", "ask", "deny"]
PolicyAction = Literal["read", "edit", "shell", "task"]
TunnelMode = Literal["none", "quick", "named"]


def default_forbidden_segments() -> list[str]:
    return [
        ".ssh",
        ".cloudflared",
        ".gnupg",
        ".winmcp-spill",
        ".winmcp-cache",
        ".winmcp-history",
        ".aws",
        ".kube",
        ".azure",
        ".docker/config.json",
        "appdata/local/google/chrome/user data",
        "appdata/local/microsoft/edge/user data",
        "appdata/local/bravesoftware/brave-browser/user data",
        "appdata/roaming/mozilla/firefox/profiles",
        "appdata/roaming/code/user/globalstorage",
        "appdata/roaming/telegram desktop/tdata",
        "windows/system32/config",
        "system volume information",
        "secrets.json",
        "secrets.local.json",
        "config.local.yaml",
        "oauth-jwt-secret",
        "oauth_clients.json",
        "oauth_refresh.json",
        "oauth_revoked.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "ntuser.dat",
        "ntds.dit",
    ]


def default_forbidden_filenames() -> list[str]:
    return [
        ".env",
        ".env.local",
        ".env.production",
        "secrets.json",
        "secrets.local.json",
        "credentials.json",
        "client_secret.json",
        "lsm.sqlite3",
        "oauth-clients.json",
        "oauth-codes.json",
        "oauth_clients.json",
        "oauth_refresh.json",
        "oauth_revoked.json",
        "config.local.yaml",
    ]


def default_system_write_protected_roots() -> list[str]:
    return [r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)", r"C:\ProgramData"]


def default_always_deny_command_patterns() -> list[str]:
    return [
        r"(?i)\bformat\s+[a-z]:",
        r"(?i)\bformat-volume\b",
        r"(?i)\bdiskpart\b",
        r"(?i)\bbcdedit\b",
        r"(?i)\bvssadmin\s+delete\s+shadows\b",
        r"(?i)\bcipher\s+/w\b",
        r"(?i)\bclear-disk\b",
        r"(?i)\brm\s+-rf\s+/(?:\s|$)",
        r"(?i)\bremove-item\b[^\r\n]*-recurse[^\r\n]*['\"]?[a-z]:[\\/]['\"]?(?:\s|$)",
        r"(?i)\bremove-item\b[^\r\n]*[a-z]:[\\/](?:windows|program files|programdata|users)\b",
        r"(?i)\b(?:mklink\s+/[hj]|fsutil\s+hardlink\s+create|new-item\b[^\r\n]*-itemtype\s+hardlink)\b",
        r"(?i)\b(?:initialize-disk|clear-disk|remove-partition|set-disk|new-partition)\b",
        r"(?i)\b(?:remove-item|ri|rm|del|erase|rd|rmdir)\b[^\r\n]*(?:-recurse|/s)[^\r\n]*(?:\$env:(?:systemroot|windir|userprofile|programfiles)|\b[a-z]:[\\/]\*?(?:\s|$))",
        r"(?i)\b(?:rd|rmdir|del|erase)\b[^\r\n]*(?:/s|/q)[^\r\n]*\b[a-z]:[\\/]\*?(?:\s|$)",
        r"(?i)\bcd\s+[a-z]:[\\/]?\s*[;&|].*\b(?:remove-item|ri|rd|rmdir|del|erase)\b",
        r"(?i)\b(?:rd|rmdir|del|erase)\b[^\r\n]*/(?:s|q)[^\r\n]*[a-z]:[\\/](?:windows|program files|programdata|users)\b",
        r"(?i)\breg\s+save\s+hklm\\(sam|system|security)\b",
        r"(?i)\bmimikatz\b",
    ]


def default_ask_command_patterns() -> list[str]:
    return [
        r"(?i)\bremove-item\b[^\r\n]*-(?:r|rec|recurse)\b",
        r"(?i)\brm\b[^\r\n]*-(?:[a-z]*r[a-z]*|recursive)\b",
        r"(?i)\b(?:rmdir|rd|del|erase)\b[^\r\n]*/(?:s|q)\b",
        r"(?i)(?:^|\s)-(?:e|ec|en|enc|encodedcommand)\b",
        r"(?i)\b(invoke-expression|iex|frombase64string)\b",
        r"(?i)\b(invoke-webrequest|iwr|curl|wget)\b.*(\||iex|invoke-expression|bash|sh|powershell)",
        r"(?i)\b(reg\s+(add|delete|import)|set-itemproperty|new-itemproperty|remove-itemproperty)\b",
        r"(?i)\b(schtasks|register-scheduledtask|sc\.exe|new-service|set-service|stop-service)\b",
        r"(?i)\b(net\s+(user|localgroup|share)|netsh|set-executionpolicy|runas|start-process\s+.*-verb\s+runas)\b",
        r"(?i)\b(shutdown|restart-computer|stop-computer)\b",
        r"(?i)\b(git\s+push|ssh|scp|sftp|rsync)\b",
    ]


class PolicyRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: PolicyAction
    resource: str
    effect: PolicyEffect


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_ttl_s: int = Field(default=120, ge=5, le=3600)
    approval_wait_s: int = Field(default=45, ge=0, le=120)
    command_timeout_s: int = Field(default=45, ge=1, le=300)
    max_write_bytes: int = Field(default=10_000_000, ge=1024)
    max_foreground_commands: int = Field(default=2, ge=1, le=16)
    max_concurrent_jobs: int = Field(default=8, ge=1, le=64)
    max_job_log_bytes: int = Field(default=5_000_000, ge=1024)
    history_max_snapshots: int = Field(default=20, ge=1, le=200)
    session_idle_timeout_s: int = Field(default=1800, ge=60)
    spill_ttl_s: int = Field(default=604_800, ge=60)
    cache_ttl_s: int = Field(default=86_400, ge=60)
    task_tools_enabled: bool = True
    allow_windows_powershell_5_1: bool = False

class RateLimitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    per_minute: int = Field(default=60, ge=1)
    per_hour: int = Field(default=300, ge=1)
    per_day: int = Field(default=2000, ge=1)


class ServerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: ServerMode = "standalone"
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8765, ge=1, le=65535)
    public_base_url: str | None = None
    console_enabled: bool = True
    desktop_approval: bool = True
    console_session_minutes: int = Field(default=120, ge=1, le=1440)
    allowed_origins: list[str] = Field(default_factory=list)
    instructions: str = ""
    upstream_url: str = "http://127.0.0.1:8766"
    upstream_timeout_s: float = Field(default=60.0, ge=1.0, le=600.0)
    require_upstream_auth: bool = True
    upstream_readonly_tools: list[str] = Field(default_factory=list)
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)

    @field_validator("public_base_url")
    @classmethod
    def _trim_public_url(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else value


class OAuthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    state_dir: str = "state"
    secrets_file: str = "secrets.local.json"
    code_ttl_s: int = Field(default=300, ge=30, le=900)
    access_token_ttl_s: int = Field(default=604_800, ge=60)
    refresh_token_ttl_s: int = Field(default=2_592_000, ge=300)
    refresh_grace_s: int = Field(default=300, ge=0, le=3600)
    token_cache_ttl_s: int = Field(default=30, ge=0, le=300)
    token_cache_max: int = Field(default=256, ge=1, le=4096)
    max_clients: int = Field(default=256, ge=1, le=4096)
    allow_localhost_no_auth: bool = False
    owner_password: str = ""


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: AgentMode = "guarded_workspace"
    default_workspace: str = "."
    writable_roots: list[str] = Field(default_factory=list)
    extra_forbidden_paths: list[str] = Field(default_factory=list)
    system_write_protected_roots: list[str] = Field(default_factory=default_system_write_protected_roots)
    forbidden_segments: list[str] = Field(default_factory=default_forbidden_segments)
    forbidden_filenames: list[str] = Field(default_factory=default_forbidden_filenames)
    always_deny_command_patterns: list[str] = Field(default_factory=default_always_deny_command_patterns)
    ask_command_patterns: list[str] = Field(default_factory=default_ask_command_patterns)
    write_outside_workspace: PolicyEffect = "ask"
    shell_outside_workspace: PolicyEffect = "ask"
    rules: list[PolicyRule] = Field(default_factory=list)


class RedactorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    max_response_chars: int = 120_000
    inline_spillover_chars: int = 16_000
    secret_files: list[str] = Field(default_factory=list)


class WindowsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    everything: bool = False
    gui: bool = False
    python: bool = False
    image: bool = False
    everything_exe: str = r"C:\Program Files (x86)\Everything\Everything.exe"
    es_exe: str | None = None
    python_executable: str | None = None


class BrowserConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    headless: bool = True
    profiles_dir: str = "state/browser_profiles"
    navigation_timeout_s: int = Field(default=30, ge=1, le=120)


class TunnelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: TunnelMode = "none"
    cloudflared_exe: str | None = None
    cloudflared_config: str | None = None
    protocol: str = "http2"
    public_base_url: str | None = None


class AuditConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    log_path: str = "logs/guard_audit.jsonl"
    ring_buffer_size: int = Field(default=500, ge=50, le=10_000)


class GuardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    server: ServerConfig = Field(default_factory=ServerConfig)
    oauth: OAuthConfig = Field(default_factory=OAuthConfig)
    tunnel: TunnelConfig = Field(default_factory=TunnelConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    redactor: RedactorConfig = Field(default_factory=RedactorConfig)
    windows: WindowsConfig = Field(default_factory=WindowsConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    base_dir: Path = Field(default_factory=lambda: Path.cwd(), exclude=True)

    @model_validator(mode="after")
    def _validate_workspace(self) -> "GuardConfig":
        if not self.policy.default_workspace.strip():
            raise ValueError("policy.default_workspace must not be empty")
        return self

    def resolve_local_path(self, raw: str | Path) -> Path:
        expanded = Path(os.path.expandvars(os.path.expanduser(str(raw))))
        if expanded.is_absolute():
            return expanded
        return (self.base_dir / expanded).resolve()

    @property
    def workspace(self) -> Path:
        return self.resolve_local_path(self.policy.default_workspace)

    def policy_config(self) -> PolicyConfig:
        data = self.policy.model_copy(deep=True)
        data.default_workspace = str(self.workspace)
        data.system_write_protected_roots = [str(self.resolve_local_path(root)) for root in data.system_write_protected_roots]
        return data


def load_config(path: str | Path | None = None) -> GuardConfig:
    env_path = os.getenv("WIN_MCP_GUARD_CONFIG")
    target = Path(path or env_path or "config.local.yaml")
    if not target.exists():
        example = target.with_name("config.example.yaml")
        if path is None and env_path is None and example.exists():
            target = example
        else:
            if path is not None or env_path is not None:
                raise FileNotFoundError(f"config file not found: {target}")
            cfg = GuardConfig()
            cfg.base_dir = Path.cwd().resolve()
            return cfg

    raw_data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    if not isinstance(raw_data, dict):
        raise ValueError(f"{target} must contain a YAML mapping")
    cfg = GuardConfig.model_validate(raw_data)
    cfg.base_dir = target.resolve().parent
    return cfg
