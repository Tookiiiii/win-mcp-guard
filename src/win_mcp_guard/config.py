from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

PolicyMode = Literal["turbo", "guarded_workspace", "strict_readonly", "approval_all"]
ServerMode = Literal["standalone", "proxy"]
TunnelMode = Literal["none", "named", "quick"]


def default_forbidden_segments() -> list[str]:
    """Path segments/subpaths that are ALWAYS blocked (read & write) on Windows hosts."""
    return [
        ".ssh",
        ".cloudflared",
        ".gnupg",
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
        "secrets.quick_tunnel.json",
        "config.local.yaml",
        "oauth-jwt-secret",
        "oauth_clients.json",
        "oauth_refresh.json",
        "tools_state.json",
        "console_profile",
        "browser_profiles",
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
        "secrets.quick_tunnel.json",
        "credentials.json",
        "client_secret.json",
        "lsm.sqlite3",
        "oauth-clients.json",
        "oauth-codes.json",
        "oauth_clients.json",
        "oauth_refresh.json",
        "tools_state.json",
        "config.local.yaml",
    ]


def default_system_write_protected_roots() -> list[str]:
    return [
        r"C:\Windows",
        r"C:\Program Files",
        r"C:\Program Files (x86)",
        r"C:\ProgramData",
    ]


def default_always_deny_command_patterns() -> list[str]:
    return [
        r"(?i)\bformat\s+[a-z]:",
        r"(?i)\bdiskpart\b",
        r"(?i)\bbcdedit\b",
        r"(?i)\bvssadmin\s+delete\s+shadows\b",
        r"(?i)\bcipher\s+/w\b",
        r"(?i)\bclear-disk\b",
        r"(?i)\brm\s+-rf\s+/(?:\s|$)",
        r"(?i)\bremove-item\b[^\r\n]*-recurse[^\r\n]*['\"]?[a-z]:\\['\"]?(?:\s|$)",
        r"(?i)\breg\s+save\s+hklm\\(sam|system|security)\b",
        r"(?i)\bmimikatz\b",
    ]


def default_approval_command_patterns() -> list[str]:
    return [
        # Recursive / mass destructive file operations (single temp file cleanup is allowed in workspace!)
        r"(?i)\bremove-item\b[^\r\n]*-(?:r|rec|recurse)\b",
        r"(?i)\brm\b[^\r\n]*-(?:[a-z]*r[a-z]*|recursive)\b",
        r"(?i)\b(?:rmdir|rd|del|erase)\b[^\r\n]*/(?:s|q)\b",
        # Obfuscation / download-and-execute
        r"(?i)(?:^|\s)-(?:e|ec|en|enc|encodedcommand)\b",
        r"(?i)\b(invoke-expression|iex|frombase64string)\b",
        r"(?i)\b(invoke-webrequest|iwr|curl|wget)\b.*(\||iex|invoke-expression|bash|sh|powershell)",
        # System / registry / privilege / persistence
        r"(?i)\b(reg\s+(add|delete|import)|set-itemproperty|new-itemproperty|remove-itemproperty)\b",
        r"(?i)\b(schtasks|register-scheduledtask|sc\.exe|new-service|set-service|stop-service)\b",
        r"(?i)\b(net\s+(user|localgroup|share)|netsh|set-executionpolicy|runas|start-process\s+.*-verb\s+runas)\b",
        r"(?i)\b(shutdown|restart-computer|stop-computer)\b",
        # Outbound push / remote exec
        r"(?i)\b(git\s+push|ssh|scp|sftp|rsync)\b",
    ]


class ServerConfig(BaseModel):
    mode: ServerMode = "standalone"
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    public_base_url: str | None = None
    console_enabled: bool = True
    exit_on_console_close: bool = True
    gzip_responses: bool = True
    gzip_min_bytes: int = 1024
    # Proxy-mode-only fields (kept for optional compatibility mode)
    upstream_url: str = "http://127.0.0.1:8766"
    request_timeout_s: float = 180.0
    require_upstream_auth: bool = True


class OAuthConfig(BaseModel):
    enabled: bool = True
    secrets_file: str = "secrets.local.json"
    state_dir: str = "state"
    access_token_ttl_s: int = 604_800  # 7 days
    refresh_token_ttl_s: int = 2_592_000  # 30 days
    code_ttl_s: int = 300
    allow_localhost_no_auth: bool = False


class TunnelConfig(BaseModel):
    mode: TunnelMode = "none"
    cloudflared_exe: str | None = None
    cloudflared_config: str | None = None
    protocol: str = "http2"
    auto_reconnect: bool = True
    auto_reconnect_quick: bool = False
    watchdog_interval_s: float = 5.0


class PolicyConfig(BaseModel):
    mode: PolicyMode = "guarded_workspace"
    default_workspace: str = "."
    writable_roots: list[str] = Field(default_factory=list)
    extra_forbidden_paths: list[str] = Field(default_factory=list)
    forbidden_segments: list[str] = Field(default_factory=default_forbidden_segments)
    forbidden_filenames: list[str] = Field(default_factory=default_forbidden_filenames)
    system_write_protected_roots: list[str] = Field(
        default_factory=default_system_write_protected_roots
    )
    auto_allow_readonly_commands: bool = True
    shell_outside_writable_requires_approval: bool = True
    always_deny_command_patterns: list[str] = Field(
        default_factory=default_always_deny_command_patterns
    )
    approval_command_patterns: list[str] = Field(
        default_factory=default_approval_command_patterns
    )
    file_delete_requires_approval: bool = True
    gui_action_requires_approval: bool = True
    browser_script_requires_approval: bool = True
    link_create_requires_approval: bool = True
    mcp_manage_requires_approval: bool = True
    approval_timeout_s: int = 60


class RedactorConfig(BaseModel):
    enabled: bool = True
    max_response_chars: int = 120_000
    inline_spillover_chars: int = 16_000
    inline_spillover_tokens: int = 6_000
    max_spillover_files: int = 200
    max_spillover_bytes: int = 500_000_000
    secret_files: list[str] = Field(default_factory=list)


class EverythingToolConfig(BaseModel):
    enabled: bool = True
    es_path: str | None = None
    everything_exe_path: str | None = r"C:\Program Files (x86)\Everything\Everything.exe"
    auto_start_everything: bool = True
    max_results: int = 100
    fallback_scan_roots: list[str] = Field(default_factory=list)


class NotifyToolConfig(BaseModel):
    enabled: bool = True
    app_id: str = "WinMCP Guard"
    fire_and_forget: bool = True


class ProfileToolConfig(BaseModel):
    enabled: bool = True
    profile_path: str = "profile.local.yaml"


class ImageOptimizationConfig(BaseModel):
    format: Literal["jpeg", "webp", "png"] = "jpeg"
    quality: int = 75
    max_side: int = 1280
    passthrough_max_bytes: int = 300_000


class ShellPoolConfig(BaseModel):
    enabled: bool = True
    size: int = 2
    prefer_pwsh: bool = True
    max_commands_per_shell: int = 200
    isolate_env: bool = True


class PyKernelConfig(BaseModel):
    enabled: bool = True
    max_sessions: int = 6
    idle_timeout_s: int = 900


class TaskContinuityConfig(BaseModel):
    nudge_enabled: bool = True
    nudge_interval: int = 8
    nudge_cooldown_s: float = 45.0
    nudge_idle_reset_s: float = 300.0


ToolProfile = Literal["full", "dev", "minimal"]


class NativeToolsConfig(BaseModel):
    enabled: bool = True
    enable_gui_tools: bool = True
    enable_browser_tools: bool = True
    tool_profile: ToolProfile = "full"
    disabled_tools: list[str] = Field(default_factory=list)
    python_executable: str | None = None
    gui_state_default_screenshot: bool = False
    gui_state_max_depth: int = 16
    browser_profiles_dir: str = "state/browser_profiles"
    browser_snapshot_default_screenshot: bool = False
    browser_text_max_chars: int = 8_000
    browser_idle_close_s: int = 600
    grep_group_by_file: bool = True
    shell_default_timeout_s: int = 30
    shell_max_timeout_s: int = 600
    max_file_read_bytes: int = 2_000_000
    max_file_write_bytes: int = 10_000_000
    shell_pool: ShellPoolConfig = Field(default_factory=ShellPoolConfig)
    py_kernel: PyKernelConfig = Field(default_factory=PyKernelConfig)
    image: ImageOptimizationConfig = Field(default_factory=ImageOptimizationConfig)
    everything: EverythingToolConfig = Field(default_factory=EverythingToolConfig)
    desktop_notify: NotifyToolConfig = Field(default_factory=NotifyToolConfig)
    machine_profile: ProfileToolConfig = Field(default_factory=ProfileToolConfig)


class SupervisorConfig(BaseModel):
    """Legacy optional upstream supervisor (only used when server.mode == 'proxy')."""

    manage_upstream: bool = False
    lsm_dir: str = ""
    lsm_port: int = 8766
    lsm_allow_full_container: bool = True
    lsm_ui_enabled: bool = False
    lsm_remote_enabled: bool = False
    lsm_oauth_access_token_ttl_s: int = 604_800
    manage_cloudflared: bool = False
    cloudflared_exe: str | None = None
    cloudflared_config: str | None = None
    cloudflared_protocol: str = "http2"
    public_base_url: str | None = None


class AuditConfig(BaseModel):
    log_path: str = "logs/guard_audit.jsonl"
    ring_buffer_size: int = 500
    max_bytes: int = 20_000_000
    backup_count: int = 3


class UpdaterConfig(BaseModel):
    enabled: bool = True
    auto_check: bool = True
    auto_apply: bool = False
    check_interval_hours: float = 6.0
    repo: str = "Tookiiiii/win-mcp-guard"
    timeout_s: float = 12.0
    notify_toast: bool = True


class GuardConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    oauth: OAuthConfig = Field(default_factory=OAuthConfig)
    tunnel: TunnelConfig = Field(default_factory=TunnelConfig)
    policy: PolicyConfig = Field(default_factory=PolicyConfig)
    redactor: RedactorConfig = Field(default_factory=RedactorConfig)
    tasks: TaskContinuityConfig = Field(default_factory=TaskContinuityConfig)
    native_tools: NativeToolsConfig = Field(default_factory=NativeToolsConfig)
    supervisor: SupervisorConfig = Field(default_factory=SupervisorConfig)
    audit: AuditConfig = Field(default_factory=AuditConfig)
    updater: UpdaterConfig = Field(default_factory=UpdaterConfig)
    base_dir: Path = Field(default_factory=lambda: Path.cwd(), exclude=True)
    config_path: Path | None = Field(default=None, exclude=True)

    def resolve_local_path(self, raw: str | Path) -> Path:
        expanded = Path(os.path.expandvars(os.path.expanduser(str(raw))))
        if expanded.is_absolute():
            return expanded
        return (self.base_dir / expanded).resolve()


def load_config(path: str | Path | None = None) -> GuardConfig:
    env_path = os.getenv("WIN_MCP_GUARD_CONFIG")
    target = Path(path or env_path or "config.local.yaml")
    if not target.exists():
        example = target.with_name("config.example.yaml")
        if path is None and env_path is None and example.exists():
            target = example
        elif not target.exists():
            cfg = GuardConfig()
            cfg.base_dir = Path.cwd().resolve()
            return cfg

    raw_data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    cfg = GuardConfig.model_validate(raw_data)
    cfg.config_path = target.resolve()
    cfg.base_dir = cfg.config_path.parent
    return cfg
