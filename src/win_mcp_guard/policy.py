from __future__ import annotations

import ipaddress
import os
import re
import shlex
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .config import PolicyConfig, PolicyMode

DecisionAction = Literal["allow", "approve", "deny"]
RiskLevel = Literal["low", "medium", "high", "critical"]

# Classification of upstream local-shell-mcp tools + native tools
READONLY_NO_PATH_TOOLS = frozenset({
    "environment_get",
    "skill_list",
    "skill_load",
    "skill_read",
    "shell_read",
    "shell_list",
    "job_list",
    "job_get",
    "job_tail",
    "gui_list",
    "gui_state",
    "link_list",
    "session_manage",
    "plan_manage",
    "audit_tail",
    "mcp_tool_search",
    "mcp_tool_inspect",
    "browser_snapshot",
    "remote_list",
    "workspace_open",
    "open_live_workspace",
    "live_workspace_reconnect",
    # Native read-only / notify / continuous-task / live-console-chat tools
    "everything_search",
    "desktop_notify",
    "machine_profile",
    "task_begin",
    "task_report",
    "task_context",
    "console_say",
})

READONLY_PATH_TOOLS: dict[str, tuple[str, ...]] = {
    "file_list": ("path",),
    "file_tree": ("cwd",),
    "file_glob": ("cwd",),
    "file_grep": ("cwd",),
    "file_read": ("path", "paths"),
    "file_outline": ("path",),
    "image_view": ("path",),
    "secret_scan": ("cwd",),
    "git_checkpoint": ("cwd",),
}

WRITE_PATH_TOOLS: dict[str, tuple[str, ...]] = {
    "file_write": ("path",),
    "file_edit": ("path",),
    "remote_transfer": ("source_path", "destination_path"),
}

DELETE_PATH_TOOLS = frozenset({"file_delete"})
PATCH_TOOLS = frozenset({"file_patch"})
LINK_CREATE_TOOLS = frozenset({"link_create"})
LINK_REVOKE_TOOLS = frozenset({"link_revoke"})

SHELL_COMMAND_TOOLS = frozenset({"run_shell", "job_start", "shell_start"})
SHELL_INPUT_TOOLS = frozenset({"shell_send"})
SHELL_STOP_TOOLS = frozenset({"shell_stop", "job_stop", "job_retry", "job_cleanup"})
PYTHON_CODE_TOOLS = frozenset({"run_python"})
GUI_MUTATION_TOOLS = frozenset({"gui_action"})
BROWSER_INTERACT_TOOLS = frozenset({"browser_session", "browser_open", "browser_act", "browser_close"})
BROWSER_SCRIPT_TOOLS = frozenset({"browser_run_script"})
DYNAMIC_MCP_ADMIN_TOOLS = frozenset({"mcp_manage", "remote_manage"})
DYNAMIC_MCP_CALL_TOOLS = frozenset({"mcp_tool_call"})

# Strictly non-mutating single-command executables allowed in strict_readonly mode
# (no arbitrary test runners, code formatters, or file-writing flags).
STRICT_READONLY_EXECUTABLES = frozenset({
    "pwd", "whoami", "hostname", "uname", "ver", "echo", "date",
    "ls", "dir", "gci", "get-childitem", "get-location", "get-date",
    "cat", "type", "get-content", "gc", "head", "tail", "wc", "sort",
    "rg", "findstr", "select-string", "grep", "where", "where.exe", "which", "get-command",
    "tree", "stat", "file", "certutil", "get-filehash",
    "get-process", "ps", "tasklist", "get-service", "ipconfig", "netstat",
})

# Safe single-command executables allowed without popup in guarded_workspace mode
# (extends STRICT_READONLY_EXECUTABLES with common dev linters/test runners).
SAFE_READONLY_EXECUTABLES = STRICT_READONLY_EXECUTABLES | frozenset({
    "pytest", "ruff", "flake8", "mypy", "tsc", "eslint",
})

SAFE_GIT_READONLY_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "branch", "tag", "rev-parse", "ls-files", "blame", "remote",
})

SAFE_VERSION_FLAGS = frozenset({"--version", "-v", "-V", "version", "--help", "-h", "-?"})

_SHELL_CHAIN_OR_REDIR_RE = re.compile(r"(?:>>?|<<?|[&|;]|\r|\n|`|\$\()")
_SHELL_PS_SUBEXPR_RE = re.compile(r"(?:@?\(|\$\{|[{}])")
_CD_COMMAND_MENTION_RE = re.compile(
    r"(?im)(?:^|[;&|])\s*(?:cd|chdir|set-location|sl|pushd|push-location|popd|pop-location)\b"
)
_WIN_PATH_IN_TEXT_RE = re.compile(r"[A-Za-z]:\\[^\s'\"<>|;,]+")
_UNC_LOOPBACK_DRIVE_RE = re.compile(
    r"^(?:\\\\|//)(?:localhost|127\.0\.0\.1|\.)[\\/]([A-Za-z])\$(?:([\\/].*)|$)",
    re.IGNORECASE,
)
_PYTHON_BIN_NAME_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)*)?|py|pythonw|pypy3?)(?:\.exe)?$", re.IGNORECASE)
_PYTHON_SYSTEM_DANGER_RE = re.compile(
    r"(?i)(?:shutil\.rmtree|winreg|ctypes\.windll|os\.system|os\.startfile|subprocess\.(?:run|popen|call|check_output|check_call))"
)
_SAFE_GIT_BRANCH_LIST_FLAGS = frozenset({
    "-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose", "-l", "--list",
    "--show-current", "--merged", "--no-merged", "--contains", "--no-contains",
    "--color", "--no-color", "--abbrev", "--no-abbrev", "--sort", "--format",
    "--points-at", "--column", "--no-column", "--ignore-case", "-i",
})
_SAFE_GIT_BRANCH_VALUE_FLAGS = frozenset({
    "--sort", "--format", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at", "--color", "--abbrev", "--column",
})
_SAFE_GIT_TAG_LIST_FLAGS = frozenset({
    "-l", "--list", "-n", "--sort", "--format", "--merged", "--no-merged",
    "--contains", "--no-contains", "--points-at", "--color", "--no-color",
    "--ignore-case", "-i", "--column", "--no-column",
})
_SAFE_GIT_TAG_VALUE_FLAGS = frozenset({
    "-n", "--sort", "--format", "--contains", "--no-contains", "--merged", "--no-merged",
    "--points-at", "--color", "--column",
})
_TURBO_SYSTEM_APPROVAL_RE = re.compile(
    r"(?i)(?:\breg\s+(?:add|delete|import)\b|\bschtasks\b|\bregister-scheduledtask\b|\bsc\.exe\b|"
    r"\bnet\s+(?:user|localgroup)\b|\bset-executionpolicy\b|\bshutdown\b|\brestart-computer\b|"
    r"(?:^|\s)-(?:e|ec|en|enc|encodedcommand)\b|"
    r"\b(?:invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget)\b.*(?:\||iex|invoke-expression))"
)
_TURBO_PYTHON_SYSTEM_APPROVAL_RE = re.compile(
    r"(?i)(?:\bwinreg\b|"
    r"\breg(?:\.exe)?[\s,'\"]+(?:add|delete|import)\b|"
    r"\bschtasks(?:\.exe)?\b|\bregister-scheduledtask\b|\bsc\.exe\b|"
    r"\bnet(?:\.exe)?[\s,'\"]+(?:user|localgroup)\b|"
    r"\bset-executionpolicy\b|\bshutdown(?:\.exe)?\b|\brestart-computer\b|"
    r"\b(?:invoke-webrequest|invoke-restmethod|iwr|irm|curl|wget)\b.*(?:\||iex|invoke-expression))"
)


@dataclass(frozen=True)
class PolicyDecision:
    action: DecisionAction
    risk: RiskLevel
    rule_id: str
    reason: str
    summary: str
    targets: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "risk": self.risk,
            "rule_id": self.rule_id,
            "reason": self.reason,
            "summary": self.summary,
            "targets": list(self.targets),
        }


def _norm_slash(value: str) -> str:
    return value.replace("\\", "/").casefold()


def _expand_windows_vars(raw: str) -> str:
    expanded = os.path.expandvars(os.path.expanduser(raw))
    # Also expand PowerShell $env:VAR style references
    def _repl(match: re.Match[str]) -> str:
        name = match.group(1)
        return os.environ.get(name, match.group(0))

    return re.sub(r"(?i)\$env:([A-Za-z_][A-Za-z0-9_]*)", _repl, expanded)


def _strip_windows_device_prefix(path: str) -> str:
    """Normalize Windows device/extended-length prefixes (\\\\?\\, \\\\.\\) for policy comparisons."""
    if sys.platform != "win32" or not path:
        return path
    lowered = path.casefold()
    if lowered.startswith("\\\\?\\unc\\"):
        return "\\\\" + path[8:]
    if lowered.startswith("//?/unc/"):
        return "//" + path[8:]
    if lowered.startswith(("\\\\?\\", "//?/", "\\\\.\\", "//./")):
        return path[4:]
    return path


def _normalize_unc_loopback_drive(path: str) -> str:
    """Normalize local admin shares like \\\\localhost\\C$\\... to C:\\... so policy checks cannot be bypassed."""
    m = _UNC_LOOPBACK_DRIVE_RE.match(path)
    if not m:
        return path
    drive = m.group(1).upper()
    rest = (m.group(2) or "\\").replace("/", "\\")
    return f"{drive}:{rest}"


def _strip_windows_ads_and_trailing(segment: str) -> str:
    """Strip NTFS Alternate Data Streams (`file::$DATA`) and Win32 trailing dots/spaces (`file. `)."""
    cleaned = segment
    # Strip NTFS ADS suffix (preserve Windows drive letter like 'C:' at index 1)
    colon_idx = cleaned.find(":")
    if colon_idx != -1 and not (colon_idx == 1 and len(cleaned) >= 2 and cleaned[0].isalpha()):
        cleaned = cleaned[:colon_idx]
    cleaned = cleaned.rstrip(". ")
    return cleaned


def _norm_policy_path(path: str | Path) -> str:
    raw = _normalize_unc_loopback_drive(_strip_windows_device_prefix(str(path)))
    return os.path.normcase(os.path.normpath(raw))


def is_valid_python_binary_path(raw_path: str) -> bool:
    """Ensure python_bin points to a genuine local Python interpreter executable name (no UNC)."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return False
    if cleaned.startswith(("\\\\", "//")):
        return False
    name = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
    return bool(_PYTHON_BIN_NAME_RE.fullmatch(name))


def parse_patch_header_path(line: str) -> str | None:
    """Parse a unified-diff `---`/`+++` header consistently across policy and file_patch."""
    if not line.startswith(("--- ", "+++ ")):
        return None
    raw = line[4:].strip().split("\t", 1)[0].strip().strip('"')
    if raw.startswith(("a/", "b/")):
        raw = raw[2:]
    return raw


_UNIFIED_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def parse_unified_diff_files(
    patch_text: str,
) -> list[tuple[str | None, str | None, list[list[str]]]]:
    """Hunk-aware unified diff parser that does not confuse `-- ` / `++ ` body lines with file headers."""
    files: list[tuple[str | None, str | None, list[list[str]]]] = []
    current_old: str | None = None
    current_new: str | None = None
    current_hunks: list[list[str]] = []
    active_hunk: list[str] | None = None
    rem_old = 0
    rem_new = 0

    for line in patch_text.splitlines(keepends=True):
        if active_hunk is not None and (rem_old > 0 or rem_new > 0):
            if line in ("\n", "\r\n") and rem_old > 0 and rem_new > 0:
                active_hunk.append(" " + line)
                rem_old -= 1
                rem_new -= 1
                continue
            if line.startswith(" "):
                active_hunk.append(line)
                rem_old = max(0, rem_old - 1)
                rem_new = max(0, rem_new - 1)
                continue
            if line.startswith("-"):
                active_hunk.append(line)
                rem_old = max(0, rem_old - 1)
                continue
            if line.startswith("+"):
                active_hunk.append(line)
                rem_new = max(0, rem_new - 1)
                continue
            if line.startswith("\\"):
                active_hunk.append(line)
                continue

        if active_hunk is not None and line.startswith("\\"):
            active_hunk.append(line)
            continue

        if line.startswith("--- "):
            if current_old is not None or current_new is not None:
                if active_hunk:
                    current_hunks.append(active_hunk)
                files.append((current_old, current_new, current_hunks))
            current_old = parse_patch_header_path(line)
            current_new = None
            current_hunks = []
            active_hunk = None
            rem_old = 0
            rem_new = 0
        elif line.startswith("+++ "):
            current_new = parse_patch_header_path(line)
        elif line.startswith("@@ "):
            if active_hunk:
                current_hunks.append(active_hunk)
            active_hunk = [line]
            m = _UNIFIED_HUNK_HEADER_RE.match(line)
            if m:
                rem_old = int(m.group(2)) if m.group(2) is not None else 1
                rem_new = int(m.group(4)) if m.group(4) is not None else 1
            else:
                rem_old = 0
                rem_new = 0
        elif active_hunk is not None and line.startswith((" ", "+", "-", "\\")):
            active_hunk.append(line)

    if current_old is not None or current_new is not None:
        if active_hunk:
            current_hunks.append(active_hunk)
        files.append((current_old, current_new, current_hunks))

    return files


_SPILL_HANDLE_RE = re.compile(r"^spill:([0-9a-fA-F]{6,12})$")
_JOB_HANDLE_RE = re.compile(r"^job:([A-Za-z0-9_-]{3,40})$")


class PolicyEngine:
    """Deterministic Windows-first security policy evaluator for MCP tool calls."""

    def __init__(
        self,
        config: PolicyConfig,
        *,
        state_dir: Path | None = None,
        guard_port: int | None = None,
    ):
        self._config = config
        self._state_dir = state_dir.resolve() if state_dir is not None else None
        self._guard_port = int(guard_port) if guard_port is not None else None
        self._mode: PolicyMode = config.mode
        self._session_writable_roots: list[Path] = []
        self._session_writable_roots_norm: tuple[str, ...] = ()
        self._cache_lock = threading.Lock()
        # Unified bounded LRU+TTL cache: (raw_path, base_str) -> (expires_mono, lexical, resolved, forbidden_reason)
        self._path_cache: OrderedDict[tuple[str, str], tuple[float, Path, Path, str | None]] = OrderedDict()
        self._path_cache_max = 4096
        self._path_cache_ttl_s = 3.0
        # Backward-compatible view reference for tests inspecting cache size/clear
        self._forbidden_cache: OrderedDict[tuple[str, str], str | None] = OrderedDict()
        self._forbidden_cache_max = 4096
        self._compile()

    def invalidate_path_cache(self) -> None:
        """Clear cached path resolution & forbidden-zone decisions (e.g. after delete/rename/config change)."""
        with self._cache_lock:
            self._path_cache.clear()
            self._forbidden_cache.clear()

    def set_state_dir(self, state_dir: Path | None) -> None:
        self._state_dir = state_dir.resolve() if state_dir is not None else None

    def resolve_special_handle(self, raw: str) -> Path | None:
        """Resolve short handles `spill:<hex6>` and `job:<job_id>` strictly inside state_dir."""
        if self._state_dir is None or not raw:
            return None
        s = raw.strip()
        m_spill = _SPILL_HANDLE_RE.fullmatch(s)
        if m_spill:
            token = m_spill.group(1).lower()
            spill_dir = (self._state_dir / "spillover").resolve()
            if spill_dir.is_dir():
                matches = sorted(
                    spill_dir.glob(f"*_{token}.txt"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                if matches:
                    return matches[0].resolve()
            return spill_dir / f"missing_{token}.txt"

        m_job = _JOB_HANDLE_RE.fullmatch(s)
        if m_job:
            jid = m_job.group(1)
            jobs_dir = (self._state_dir / "jobs").resolve()
            return (jobs_dir / f"{jid}.log").resolve()
        return None

    def _compile(self) -> None:
        self._default_workspace = self._canonical_path(self._config.default_workspace)
        self._writable_roots = [self._canonical_path(p) for p in self._config.writable_roots]
        self._writable_roots_norm = tuple(_norm_policy_path(p) for p in self._writable_roots)
        self._extra_forbidden = [self._canonical_path(p) for p in self._config.extra_forbidden_paths]
        self._extra_forbidden_norm = tuple(_norm_policy_path(p) for p in self._extra_forbidden)
        self._system_write_roots = [
            self._canonical_path(p) for p in self._config.system_write_protected_roots
        ]
        self._system_write_roots_norm = tuple(_norm_policy_path(p) for p in self._system_write_roots)
        self._forbidden_segments = [
            _norm_slash(seg).strip("/") for seg in self._config.forbidden_segments if seg.strip()
        ]
        self._forbidden_segments_plain = frozenset(
            seg for seg in self._forbidden_segments if "/" not in seg
        )
        self._forbidden_subpaths = tuple(
            seg for seg in self._forbidden_segments if "/" in seg
        )
        self._forbidden_filenames = {
            name.casefold() for name in self._config.forbidden_filenames if name.strip()
        }
        self._always_deny_res = [re.compile(p) for p in self._config.always_deny_command_patterns]
        self._approval_res = [re.compile(p) for p in self._config.approval_command_patterns]
        self.invalidate_path_cache()

    @property
    def mode(self) -> PolicyMode:
        return self._mode

    def set_mode(self, mode: PolicyMode) -> None:
        self._mode = mode
        self._config.mode = mode

    @property
    def default_workspace(self) -> Path:
        return self._default_workspace

    @property
    def writable_roots(self) -> list[Path]:
        return list(self._writable_roots)

    @property
    def session_writable_roots(self) -> list[Path]:
        return list(self._session_writable_roots)

    @property
    def all_writable_roots(self) -> list[Path]:
        return [*self._writable_roots, *self._session_writable_roots]

    def _refresh_session_roots_norm(self) -> None:
        self._session_writable_roots_norm = tuple(_norm_policy_path(p) for p in self._session_writable_roots)

    def add_session_writable_root(self, raw_path: str | Path) -> Path:
        target = self._canonical_path(raw_path)
        reason = self.forbidden_reason(str(target))
        if reason:
            raise PermissionError(f"Cannot grant forbidden path: {reason}")
        if self._is_system_protected(str(target)):
            raise PermissionError(f"Cannot hot-grant Windows system/program directory: {target}")
        if not any(_norm_policy_path(p) == _norm_policy_path(target) for p in self._session_writable_roots):
            self._session_writable_roots.append(target)
            self._refresh_session_roots_norm()
        return target

    def remove_session_writable_root(self, raw_path: str | Path) -> bool:
        target = _norm_policy_path(self._canonical_path(raw_path))
        before = len(self._session_writable_roots)
        self._session_writable_roots = [
            p for p in self._session_writable_roots if _norm_policy_path(p) != target
        ]
        changed = len(self._session_writable_roots) < before
        if changed:
            self._refresh_session_roots_norm()
        return changed

    def clear_session_writable_roots(self) -> None:
        self._session_writable_roots.clear()
        self._session_writable_roots_norm = ()

    def suggested_grant_directory(
        self,
        decision: PolicyDecision,
        *,
        base: Path | None = None,
    ) -> str | None:
        if decision.rule_id not in {
            "outside_writable_root_approval",
            "patch_outside_writable_root",
            "shell_outside_writable_root",
            "python_outside_writable_root",
        }:
            return None
        if not decision.targets:
            return None
        _, resolved = self.resolve_tool_paths(decision.targets[0], base=base)
        candidate = resolved if resolved.is_dir() else resolved.parent
        if self.is_forbidden_path(str(candidate)) or self._is_system_protected(str(candidate)):
            return None
        return str(candidate)

    def _canonical_path(self, raw: str | Path) -> Path:
        expanded = Path(_expand_windows_vars(str(raw)))
        if not expanded.is_absolute():
            expanded = Path.cwd() / expanded
        try:
            return expanded.resolve(strict=False)
        except OSError:
            return Path(os.path.abspath(str(expanded)))

    def resolve_tool_paths(self, raw: str, base: Path | None = None) -> tuple[Path, Path]:
        """Return (lexical_path, resolved_symlink_path) so symlink escapes cannot bypass rules."""
        special = self.resolve_special_handle(str(raw or ""))
        if special is not None:
            return special, special
        anchor = base or self._default_workspace
        expanded = Path(_expand_windows_vars(str(raw or ".")))
        if not expanded.is_absolute():
            combined = anchor / expanded
        else:
            combined = expanded
        lexical = Path(os.path.abspath(str(combined)))
        try:
            resolved = combined.resolve(strict=False)
        except OSError:
            resolved = lexical
        return lexical, resolved

    def _resolve_and_check_cached(self, raw_path: str, base: Path | None = None) -> tuple[Path, Path, str | None]:
        """Unified TTL-bounded LRU cache for (lexical, resolved, forbidden_reason)."""
        cache_key = (raw_path, str(base) if base is not None else "")
        now = time.monotonic()
        with self._cache_lock:
            hit = self._path_cache.get(cache_key)
            if hit is not None and hit[0] > now:
                self._path_cache.move_to_end(cache_key)
                return hit[1], hit[2], hit[3]

        lexical, resolved = self.resolve_tool_paths(raw_path, base=base)
        reason = self._check_candidate_forbidden(lexical)
        if reason is None and resolved != lexical:
            reason = self._check_candidate_forbidden(resolved)

        expires = now + self._path_cache_ttl_s
        with self._cache_lock:
            self._path_cache[cache_key] = (expires, lexical, resolved, reason)
            self._path_cache.move_to_end(cache_key)
            if len(self._path_cache) > self._path_cache_max:
                self._path_cache.popitem(last=False)
            self._forbidden_cache[cache_key] = reason
            self._forbidden_cache.move_to_end(cache_key)
            if len(self._forbidden_cache) > self._forbidden_cache_max:
                self._forbidden_cache.popitem(last=False)
        return lexical, resolved, reason

    @staticmethod
    def _is_under_norm(p_norm: str, r_norm: str) -> bool:
        try:
            return os.path.commonpath([p_norm, r_norm]) == r_norm
        except ValueError:
            # Different Windows drives (e.g. C:\ vs D:\)
            return False

    def _is_under(self, path: Path, root: Path) -> bool:
        p_norm = _norm_policy_path(path)
        r_norm = _norm_policy_path(root)
        return self._is_under_norm(p_norm, r_norm)

    def _check_candidate_forbidden(self, candidate: Path) -> str | None:
        cand_str = str(candidate)
        # 1. Explicit forbidden absolute paths
        if self._extra_forbidden_norm:
            p_norm = _norm_policy_path(cand_str)
            for forbidden_root, r_norm in zip(self._extra_forbidden, self._extra_forbidden_norm):
                if self._is_under_norm(p_norm, r_norm):
                    return f"Path hits forbidden directory: {forbidden_root}"

        # 2. Exact filename matches (normalize NTFS ADS `::$DATA` and Win32 trailing dots/spaces)
        name_low = _strip_windows_ads_and_trailing(candidate.name).casefold()
        if name_low in self._forbidden_filenames or candidate.name.casefold() in self._forbidden_filenames:
            return f"Filename is in forbidden list: {candidate.name}"

        # 3. Single-segment forbidden names (slash-normalized so Windows backslash paths match on POSIX too)
        if self._forbidden_segments_plain:
            for raw_part in _norm_slash(cand_str).split("/"):
                if not raw_part:
                    continue
                norm_part = _strip_windows_ads_and_trailing(raw_part)
                if raw_part in self._forbidden_segments_plain or (
                    norm_part and norm_part in self._forbidden_segments_plain
                ):
                    return f"Path matches forbidden segment: {norm_part or raw_part}"

        # 4. Multi-segment forbidden subpaths
        if self._forbidden_subpaths:
            norm_parts = [_strip_windows_ads_and_trailing(p) for p in _norm_slash(cand_str).split("/")]
            norm_str = "/".join(norm_parts)
            norm_trailing = f"{norm_str}/"
            for seg in self._forbidden_subpaths:
                if f"/{seg}/" in norm_trailing or norm_str.endswith(f"/{seg}"):
                    return f"Path matches forbidden subpath: {seg}"
        return None

    def forbidden_reason_lexical(self, raw_path: str, base: Path | None = None) -> str | None:
        """Fast lexical forbidden-zone check without Path.resolve() (safe for verified non-symlink DirEntry)."""
        anchor = base or self._default_workspace
        expanded = Path(_expand_windows_vars(str(raw_path or ".")))
        combined = expanded if expanded.is_absolute() else (anchor / expanded)
        lexical = Path(os.path.abspath(str(combined)))
        return self._check_candidate_forbidden(lexical)

    def forbidden_reason(self, raw_path: str, base: Path | None = None) -> str | None:
        _, _, reason = self._resolve_and_check_cached(raw_path, base=base)
        return reason

    def is_forbidden_path(self, raw_path: str, base: Path | None = None) -> bool:
        return self.forbidden_reason(raw_path, base=base) is not None

    def is_writable_path(self, raw_path: str, base: Path | None = None) -> bool:
        lexical, resolved, reason = self._resolve_and_check_cached(raw_path, base=base)
        if reason is not None:
            return False
        candidates_norm = (
            (_norm_policy_path(lexical),)
            if lexical == resolved
            else (
                _norm_policy_path(lexical),
                _norm_policy_path(resolved),
            )
        )
        for p_norm in candidates_norm:
            for sys_norm in self._system_write_roots_norm:
                if self._is_under_norm(p_norm, sys_norm):
                    return False
        roots_norm = (*self._writable_roots_norm, *self._session_writable_roots_norm)
        return all(
            any(self._is_under_norm(p_norm, r_norm) for r_norm in roots_norm)
            for p_norm in candidates_norm
        )

    def _is_system_protected(self, raw_path: str, base: Path | None = None) -> bool:
        if not self._system_write_roots_norm:
            return False
        lexical, resolved, _ = self._resolve_and_check_cached(raw_path, base=base)
        p_lex = _norm_policy_path(lexical)
        for sys_norm in self._system_write_roots_norm:
            if self._is_under_norm(p_lex, sys_norm):
                return True
        if resolved != lexical:
            p_res = _norm_policy_path(resolved)
            for sys_norm in self._system_write_roots_norm:
                if self._is_under_norm(p_res, sys_norm):
                    return True
        return False

    def _text_mentions_forbidden(self, text: str) -> str | None:
        folded = _norm_slash(_expand_windows_vars(text))
        for seg in self._forbidden_segments:
            if len(seg) <= 3:
                continue
            if seg in folded:
                return f"Command/code references forbidden path pattern: {seg}"
        for fname in self._forbidden_filenames:
            if fname in {".env"}:
                if re.search(
                    r"(?:^|[\s/\\'\"])\.env(?:\.local|\.production)?(?:\.+(?=[\s'\"/:;\\]|$)|:[^\s'\"]*)?(?:$|[\s'\"])",
                    folded,
                ):
                    return f"Command/code references forbidden file: {fname}"
            elif fname in folded:
                return f"Command/code references forbidden file: {fname}"
        for match in _WIN_PATH_IN_TEXT_RE.finditer(text):
            reason = self.forbidden_reason(match.group(0))
            if reason:
                return reason
        return None

    def _is_safe_readonly_command(self, command: str, *, strict: bool = False) -> bool:
        stripped = command.strip()
        if not stripped:
            return True
        if _SHELL_CHAIN_OR_REDIR_RE.search(stripped) or _SHELL_PS_SUBEXPR_RE.search(stripped):
            return False
        try:
            tokens = shlex.split(stripped, posix=False)
        except ValueError:
            return False
        if not tokens:
            return True
        raw_exe_tok = tokens[0].strip("\"'")
        # Reject explicit local/relative/UNC executable paths (e.g. ./ls, C:\Temp\whoami.exe, \\host\share\echo.exe)
        if "/" in raw_exe_tok or "\\" in raw_exe_tok or ":" in raw_exe_tok:
            return False
        exe = raw_exe_tok.casefold()
        if exe.endswith(".exe"):
            exe_stem = exe[:-4]
        else:
            exe_stem = exe

        args = [t.strip("\"'") for t in tokens[1:]]
        if exe_stem in {"python", "python3", "py", "node", "npm", "pnpm", "uv", "pip", "cargo", "go"}:
            if len(args) == 1 and args[0].casefold() in SAFE_VERSION_FLAGS:
                return True
            if exe_stem in {"pip", "uv"} and args[:1] == ["list"]:
                return True
            return False

        if exe_stem == "git":
            if not args:
                return True
            if strict and any(
                a == "-c"
                or (a.startswith("-c") and not a.startswith("--"))
                or a == "--config-env"
                or a.startswith("--config=")
                for a in args
            ):
                return False
            sub = args[0].casefold()
            if sub in SAFE_GIT_READONLY_SUBCOMMANDS:
                sub_args = args[1:]
                # Guard `git branch` & `git tag` strictly to read-only listing/inspection flags
                # (blocks creating branches/tags, `-f`/`--force`, `-d`/`-D`, `-m`/`-M`, `-c`/`-C`, etc.)
                if sub == "branch":
                    expect_val = False
                    has_list_flag = False
                    for a in sub_args:
                        if expect_val:
                            expect_val = False
                            continue
                        if a in {"-l", "--list"}:
                            has_list_flag = True
                            continue
                        if a in _SAFE_GIT_BRANCH_LIST_FLAGS:
                            if a in _SAFE_GIT_BRANCH_VALUE_FLAGS:
                                expect_val = True
                            continue
                        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _SAFE_GIT_BRANCH_VALUE_FLAGS:
                            continue
                        if has_list_flag and not a.startswith("-"):
                            continue
                        return False
                    return True
                if sub == "tag":
                    expect_val = False
                    has_list_flag = False
                    for a in sub_args:
                        if expect_val:
                            expect_val = False
                            continue
                        if a in {"-l", "--list"}:
                            has_list_flag = True
                            continue
                        if a in _SAFE_GIT_TAG_LIST_FLAGS:
                            if a in _SAFE_GIT_TAG_VALUE_FLAGS:
                                expect_val = True
                            continue
                        if a.startswith("--") and "=" in a and a.split("=", 1)[0] in _SAFE_GIT_TAG_VALUE_FLAGS:
                            continue
                        if has_list_flag and not a.startswith("-"):
                            continue
                        return False
                    return True
                if sub == "remote" and any(a not in {"-v", "--verbose"} for a in sub_args):
                    return False
                if strict and any(
                    a == "--output" or a.startswith("--output=") or a == "-o"
                    for a in sub_args
                ):
                    return False
                return True
            return False

        if exe_stem == "rg":
            # Block ripgrep preprocessor execution flags (`--pre <cmd>`, `--pre-glob`)
            if any(
                a.casefold() in {"--pre", "--pre-glob"}
                or a.casefold().startswith(("--pre=", "--pre-glob="))
                for a in args
            ):
                return False

        if exe_stem == "sort":
            # Block file-writing output flags (`sort -o out`, `sort -uo out`, `sort --output=...`, Windows `sort /o out`)
            for a in args:
                al = a.casefold()
                if al in {"-o", "/o", "--output"} or al.startswith(("--output=", "-o", "/o")):
                    return False
                if len(al) >= 2 and al[0] == "-" and al[1] != "-" and "o" in al[1:]:
                    return False

        if exe_stem == "certutil":
            if not args or args[0].casefold() != "-hashfile":
                return False
            dangerous_certutil = {"-urlcache", "-decode", "-decodehex", "-encode", "-split", "-f", "-config"}
            return not any(a.casefold() in dangerous_certutil for a in args[1:])

        allowed = STRICT_READONLY_EXECUTABLES if strict else SAFE_READONLY_EXECUTABLES
        return exe_stem in allowed or exe in allowed

    @staticmethod
    def _extract_cd_target(command: str) -> str | None:
        """Extract directory target from a single `cd` / `Set-Location` / `pushd` step for batch CWD tracking."""
        stripped = command.strip()
        if not stripped or _SHELL_CHAIN_OR_REDIR_RE.search(stripped):
            return None
        try:
            tokens = shlex.split(stripped, posix=False)
        except ValueError:
            return None
        if not tokens:
            return None
        verb = tokens[0].strip("\"'").casefold()
        if verb not in {"cd", "chdir", "set-location", "sl", "pushd", "push-location"}:
            return None
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx].strip("\"'")
            low = tok.casefold()
            if low in {"/d", "-path", "-literalpath", "--"}:
                idx += 1
                continue
            if low.startswith(("-path:", "-literalpath:")):
                val = tok.split(":", 1)[1].strip("\"'")
                return val or None
            if tok == "-":
                # `cd -` jumps to previous directory (unknown target): let caller treat CWD as untrusted
                return None
            if tok.startswith("-"):
                idx += 1
                continue
            return tok or None
        return None

    def _extract_patch_paths(self, patch_text: str, cwd_path: Path) -> list[str]:
        found: list[str] = []
        for old_p, new_p, _ in parse_unified_diff_files(patch_text):
            for candidate in (old_p, new_p):
                if not candidate or candidate in {"/dev/null", "dev/null"}:
                    continue
                found.append(candidate)
        return list(dict.fromkeys(found))

    def _extract_path_list(self, value: Any) -> list[str]:
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        return []

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        *,
        base: Path | None = None,
    ) -> PolicyDecision:
        args = arguments or {}

        # 1. Pure read-only tools without host paths
        if tool_name in READONLY_NO_PATH_TOOLS:
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="readonly_tool",
                reason="Safe read-only or notification tool.",
                summary=f"{tool_name}",
            )

        # 2. Read-only tools that take filesystem paths
        if tool_name in READONLY_PATH_TOOLS:
            paths: list[str] = []
            for key in READONLY_PATH_TOOLS[tool_name]:
                if key in args and args.get(key) is not None:
                    paths.extend(self._extract_path_list(args.get(key)))
            if not paths:
                paths = ["."]
            for raw in paths:
                reason = self.forbidden_reason(raw, base=base)
                if reason:
                    return PolicyDecision(
                        action="deny",
                        risk="critical",
                        rule_id="forbidden_path_read",
                        reason=reason,
                        summary=f"{tool_name}({raw})",
                        targets=tuple(paths),
                    )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="readonly_path_allowed",
                reason="Whole-PC read-only access allowed outside forbidden zones.",
                summary=f"{tool_name}({', '.join(paths[:3])})",
                targets=tuple(paths),
            )

        # 3. Link revoke (low-risk cleanup)
        if tool_name in LINK_REVOKE_TOOLS:
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="link_revoke",
                reason="Revoking public file link reduces exposure.",
                summary=f"{tool_name}",
            )

        # 4. Public download link creation -> always check forbidden + require approval
        if tool_name in LINK_CREATE_TOOLS:
            raw_path = str(args.get("path", ""))
            reason = self.forbidden_reason(raw_path, base=base)
            if reason:
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="forbidden_link_create",
                    reason=reason,
                    summary=f"link_create({raw_path})",
                    targets=(raw_path,),
                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks creating public download links.",
                    summary=f"link_create({raw_path})",
                    targets=(raw_path,),
                )
            if self._config.link_create_requires_approval or self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="link_create_approval",
                    reason="Creating a public download URL exposes a local file externally.",
                    summary=f"link_create({raw_path})",
                    targets=(raw_path,),
                )
            return PolicyDecision(
                action="allow",
                risk="medium",
                rule_id="link_create_allowed",
                reason="Link creation permitted by policy.",
                summary=f"link_create({raw_path})",
                targets=(raw_path,),
            )

        # 5. File write / edit / transfer
        if tool_name in WRITE_PATH_TOOLS:
            paths = []
            for key in WRITE_PATH_TOOLS[tool_name]:
                if key in args:
                    paths.extend(self._extract_path_list(args.get(key)))
            paths = [p for p in paths if str(p).strip()]
            if not paths:
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="missing_write_path",
                    reason=f"{tool_name} requires an explicit non-empty target path.",
                    summary=f"{tool_name}(<missing path>)",
                )
            for raw in paths:
                reason = self.forbidden_reason(raw, base=base)
                if reason:
                    return PolicyDecision(
                        action="deny",
                        risk="critical",
                        rule_id="forbidden_path_write",
                        reason=reason,
                        summary=f"{tool_name}({raw})",
                        targets=tuple(paths),
                    )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks file modifications.",
                    summary=f"{tool_name}({', '.join(paths)})",
                    targets=tuple(paths),
                )

            write_targets = (
                self._extract_path_list(args.get("destination_path"))
                if tool_name == "remote_transfer"
                else paths
            )
            for raw in write_targets:
                if self._is_system_protected(raw, base=base):
                    return PolicyDecision(
                        action="approve",
                        risk="critical",
                        rule_id="system_path_write_approval",
                        reason=f"Target is inside a Windows system/program directory: {raw}",
                        summary=f"{tool_name}({raw})",
                        targets=tuple(write_targets),
                    )
                if self._mode != "turbo" and not self.is_writable_path(raw, base=base):
                    return PolicyDecision(
                        action="approve",
                        risk="high",
                        rule_id="outside_writable_root_approval",
                        reason=f"Write target is outside configured writable_roots: {raw}",
                        summary=f"{tool_name}({raw})",
                        targets=tuple(write_targets),
                    )

            if self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="approval_all_write",
                    reason="approval_all mode requires confirmation for file writes.",
                    summary=f"{tool_name}({', '.join(write_targets)})",
                    targets=tuple(write_targets),
                )

            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="turbo_write_allowed" if self._mode == "turbo" else "writable_root_allowed",
                reason="Write allowed by active policy.",
                summary=f"{tool_name}({', '.join(write_targets)})",
                targets=tuple(write_targets),
            )

        # 6. Unified diff file_patch
        if tool_name in PATCH_TOOLS:
            cwd_raw = str(args.get("cwd") or ".")
            _, cwd_resolved, _ = self._resolve_and_check_cached(cwd_raw, base=base)
            patch_text = str(args.get("patch", ""))
            patch_targets = self._extract_patch_paths(patch_text, cwd_resolved) or [cwd_raw]
            for raw in patch_targets:
                reason = self.forbidden_reason(raw, base=cwd_resolved)
                if reason:
                    return PolicyDecision(
                        action="deny",
                        risk="critical",
                        rule_id="forbidden_patch_target",
                        reason=reason,
                        summary=f"file_patch({raw})",
                        targets=tuple(patch_targets),
                    )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks applying patches.",
                    summary=f"file_patch({', '.join(patch_targets[:3])})",
                    targets=tuple(patch_targets),
                )
            for raw in patch_targets:
                if self._is_system_protected(raw, base=cwd_resolved):
                    return PolicyDecision(
                        action="approve",
                        risk="critical",
                        rule_id="system_patch_approval",
                        reason=f"Patch target is inside a Windows system directory: {raw}",
                        summary=f"file_patch({raw})",
                        targets=tuple(patch_targets),
                    )
                if self._mode != "turbo" and not self.is_writable_path(raw, base=cwd_resolved):
                    return PolicyDecision(
                        action="approve",
                        risk="high",
                        rule_id="patch_outside_writable_root",
                        reason=f"Patch target is outside writable_roots: {raw}",
                        summary=f"file_patch({', '.join(patch_targets[:3])})",
                        targets=tuple(patch_targets),
                    )
            if self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="approval_all_patch",
                    reason="approval_all mode requires confirmation for file_patch.",
                    summary=f"file_patch({', '.join(patch_targets[:3])})",
                    targets=tuple(patch_targets),
                )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="turbo_patch_allowed" if self._mode == "turbo" else "patch_writable_root_allowed",
                reason="All patch targets allowed by active policy.",
                summary=f"file_patch({', '.join(patch_targets[:3])})",
                targets=tuple(patch_targets),
            )

        # 7. File delete
        if tool_name in DELETE_PATH_TOOLS:
            raw_path = args.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="file_delete_missing_path",
                    reason="file_delete requires an explicit non-empty path.",
                    summary="file_delete(<missing path>)",
                    targets=(),
                )
            recursive = bool(args.get("recursive", False))
            reason = self.forbidden_reason(raw_path, base=base)
            if reason:
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="forbidden_path_delete",
                    reason=reason,
                    summary=f"file_delete({raw_path}, recursive={recursive})",
                    targets=(raw_path,),
                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks file deletion.",
                    summary=f"file_delete({raw_path})",
                    targets=(raw_path,),
                )
            if self._is_system_protected(raw_path, base=base):
                return PolicyDecision(
                    action="approve",
                    risk="critical",
                    rule_id="system_path_delete_approval",
                    reason=f"Deleting inside Windows system/program directory: {raw_path}",
                    summary=f"file_delete({raw_path}, recursive={recursive})",
                    targets=(raw_path,),
                )
            if self._mode == "turbo":
                if recursive and not self.is_writable_path(raw_path, base=base):
                    return PolicyDecision(
                        action="approve",
                        risk="critical",
                        rule_id="turbo_recursive_delete_outside_workspace",
                        reason=f"Recursive delete outside writable_roots requires confirmation: {raw_path}",
                        summary=f"file_delete({raw_path}, recursive=True)",
                        targets=(raw_path,),
                    )
                return PolicyDecision(
                    action="allow",
                    risk="medium",
                    rule_id="turbo_delete_allowed",
                    reason="Turbo mode allows non-system file deletion.",
                    summary=f"file_delete({raw_path}, recursive={recursive})",
                    targets=(raw_path,),
                )
            writable = self.is_writable_path(raw_path, base=base)
            risk: RiskLevel = "critical" if (recursive or not writable) else "high"
            if self._config.file_delete_requires_approval or recursive or not writable or self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk=risk,
                    rule_id="file_delete_approval",
                    reason=f"Deleting local file/folder (recursive={recursive}) requires confirmation.",
                    summary=f"file_delete({raw_path}, recursive={recursive})",
                    targets=(raw_path,),
                )
            return PolicyDecision(
                action="allow",
                risk="medium",
                rule_id="file_delete_allowed",
                reason="Delete inside writable root allowed by policy.",
                summary=f"file_delete({raw_path})",
                targets=(raw_path,),
            )

        # 8. Shell execution tools
        if tool_name in SHELL_COMMAND_TOOLS:
            cwd = str(args.get("cwd") or ".")
            raw_commands = args.get("commands")
            batch_cmds: list[str] = []
            if isinstance(raw_commands, list) and raw_commands:
                batch_cmds = [str(c) for c in raw_commands if str(c).strip()]
            single_cmd = str(args.get("command") or "")
            if batch_cmds:
                all_cmds = ([single_cmd] if single_cmd.strip() else []) + batch_cmds
                sim_cwd = cwd
                cwd_untrusted = False
                decisions: list[PolicyDecision] = []
                for cmd in all_cmds:
                    decisions.append(
                        self._evaluate_shell(
                            tool_name=tool_name,
                            command=cmd,
                            cwd=sim_cwd,
                            base=base,
                            cwd_untrusted=cwd_untrusted,
                        )
                    )
                    cd_target = self._extract_cd_target(cmd)
                    if cd_target and not cwd_untrusted:
                        cur_base, _ = self.resolve_tool_paths(sim_cwd, base=base)
                        next_lex, _ = self.resolve_tool_paths(cd_target, base=cur_base)
                        sim_cwd = str(next_lex)
                    elif _CD_COMMAND_MENTION_RE.search(cmd):
                        # Chained or dynamic `cd` (e.g. `cd /outside && echo ok`): subsequent
                        # batch steps cannot be assumed to stay inside writable_roots.
                        cwd_untrusted = True
                action_rank = {"allow": 0, "approve": 1, "deny": 2}
                risk_rank = {"low": 0, "medium": 1, "high": 2, "critical": 3}
                strictest = max(
                    decisions,
                    key=lambda d: (action_rank.get(d.action, 0), risk_rank.get(d.risk, 0)),
                )
                if len(all_cmds) > 1 and strictest.action == "allow":
                    return PolicyDecision(
                        action="allow",
                        risk=strictest.risk,
                        rule_id=strictest.rule_id,
                        reason=f"All {len(all_cmds)} batch shell commands allowed by policy.",
                        summary=f"{tool_name}(batch={len(all_cmds)} cmds, cwd={cwd})",
                        targets=strictest.targets,
                    )
                return strictest
            single_cd_untrusted = bool(
                _CD_COMMAND_MENTION_RE.search(single_cmd)
                and (_SHELL_CHAIN_OR_REDIR_RE.search(single_cmd) or self._extract_cd_target(single_cmd) is None)
            )
            return self._evaluate_shell(
                tool_name=tool_name,
                command=single_cmd,
                cwd=cwd,
                base=base,
                cwd_untrusted=single_cd_untrusted,
            )

        if tool_name in SHELL_INPUT_TOOLS:
            text = str(args.get("input_text") or "")
            return self._evaluate_shell(
                tool_name=tool_name,
                command=text,
                cwd=".",
                is_interactive_input=True,
                base=base,
            )

        if tool_name in SHELL_STOP_TOOLS:
            if self._mode == "strict_readonly" and tool_name == "job_retry":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks retrying jobs.",
                    summary=f"{tool_name}",
                )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="shell_lifecycle",
                reason="Stopping/managing existing shell or job.",
                summary=f"{tool_name}",
            )

        # 9. Python execution
        if tool_name in PYTHON_CODE_TOOLS:
            code = str(args.get("code") or "")
            cwd = str(args.get("cwd") or ".")
            raw_py_bin = str(args.get("python_bin") or "").strip()
            if raw_py_bin:
                py_bin_forbidden = self.forbidden_reason(raw_py_bin, base=base)
                if py_bin_forbidden:
                    return PolicyDecision(
                        action="deny",
                        risk="critical",
                        rule_id="forbidden_python_bin",
                        reason=py_bin_forbidden,
                        summary=f"run_python(python_bin={raw_py_bin})",
                        targets=(raw_py_bin,),
                    )
                if not is_valid_python_binary_path(raw_py_bin):
                    return PolicyDecision(
                        action="deny",
                        risk="high",
                        rule_id="invalid_python_bin",
                        reason=(
                            f"python_bin must point to a Python interpreter executable "
                            f"(e.g. python.exe / python3), got: {raw_py_bin}"
                        ),
                        summary=f"run_python(python_bin={raw_py_bin})",
                        targets=(raw_py_bin,),
                    )
            cwd_forbidden = self.forbidden_reason(cwd, base=base)
            if cwd_forbidden:
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="forbidden_python_cwd",
                    reason=cwd_forbidden,
                    summary=f"run_python(cwd={cwd})",
                    targets=(cwd,),
                )
            code_forbidden = self._text_mentions_forbidden(code)
            if code_forbidden:
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="forbidden_python_code",
                    reason=code_forbidden,
                    summary=f"run_python({code[:80]!r})",
                    targets=(cwd,),
                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks arbitrary Python execution.",
                    summary=f"run_python(cwd={cwd})",
                )
            if self._mode == "turbo":
                if _TURBO_PYTHON_SYSTEM_APPROVAL_RE.search(code):
                    return PolicyDecision(
                        action="approve",
                        risk="high",
                        rule_id="turbo_python_system_approval",
                        reason="Python code contains registry, system service, privilege, or download-and-execute operations.",
                        summary=f"run_python({code.strip().splitlines()[0][:80] if code.strip() else ''})",
                        targets=(cwd,),
                    )
                return PolicyDecision(
                    action="allow",
                    risk="low",
                    rule_id="turbo_python_allowed",
                    reason="Turbo mode allows Python outside forbidden zones.",
                    summary=f"run_python(cwd={cwd})",
                    targets=(cwd,),
                )
            if _PYTHON_SYSTEM_DANGER_RE.search(code):
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="python_side_effect_approval",
                    reason="Python code contains recursive delete, subprocess, winreg, or Win32 ctypes calls.",
                    summary=f"run_python({code.strip().splitlines()[0][:80] if code.strip() else ''})",
                    targets=(cwd,),
                )
            if self._config.shell_outside_writable_requires_approval and not self.is_writable_path(cwd, base=base):
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="python_outside_writable_root",
                    reason=f"run_python cwd is outside writable_roots: {cwd}",
                    summary=f"run_python(cwd={cwd})",
                    targets=(cwd,),
                )
            if self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="approval_all_python",
                    reason="approval_all mode requires confirmation for run_python.",
                    summary=f"run_python(cwd={cwd})",
                    targets=(cwd,),
                )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="python_workspace_allowed",
                reason="Python execution inside writable workspace allowed.",
                summary=f"run_python(cwd={cwd})",
                targets=(cwd,),
            )

        # 10. Desktop GUI action
        if tool_name in GUI_MUTATION_TOOLS:
            raw_steps = args.get("steps")
            raw_actions = args.get("actions")
            if isinstance(raw_steps, list) and raw_steps:
                step_names = [
                    str(s.get("action") or "?") if isinstance(s, dict) else "?"
                    for s in raw_steps[:5]
                ]
                suffix = ", ..." if len(raw_steps) > 5 else ""
                gui_summary = f"gui_action(steps={len(raw_steps)}: {', '.join(step_names)}{suffix})"
            elif isinstance(raw_actions, list):
                gui_summary = f"gui_action(window={args.get('window_id')}, actions={len(raw_actions)})"
            else:
                gui_summary = f"gui_action({args.get('action') or args.get('window_id')})"

            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks desktop mouse/keyboard input.",
                    summary=gui_summary,
                )
            if self._mode == "turbo":
                return PolicyDecision(
                    action="allow",
                    risk="medium",
                    rule_id="turbo_gui_allowed",
                    reason="Turbo mode allows desktop GUI actions.",
                    summary=gui_summary,
                )
            if self._config.gui_action_requires_approval or self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="gui_action_approval",
                    reason="Desktop GUI automation performs live mouse/keyboard actions on your PC.",
                    summary=gui_summary,
                )
            return PolicyDecision(
                action="allow",
                risk="medium",
                rule_id="gui_action_allowed",
                reason="Desktop GUI action allowed by policy.",
                summary=gui_summary,
            )

        # 11. Browser tools
        if tool_name in BROWSER_SCRIPT_TOOLS:
            script = str(args.get("script") or "")
            forbidden = self._text_mentions_forbidden(script)
            if forbidden:
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="forbidden_browser_script",
                    reason=forbidden,
                    summary="browser_run_script",
                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks Playwright script execution.",
                    summary="browser_run_script",
                )
            if self._config.browser_script_requires_approval or self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="browser_script_approval",
                    reason="browser_run_script runs arbitrary Python Playwright code on your host.",
                    summary=f"browser_run_script(cwd={args.get('cwd', '.')})",
                )
            return PolicyDecision(
                action="allow",
                risk="medium",
                rule_id="browser_script_allowed",
                reason="Browser script allowed by policy.",
                summary="browser_run_script",
            )

        if tool_name in BROWSER_INTERACT_TOOLS:
            # Block local file:// or dangerous URL schemes from bypassing filesystem forbidden zones!
            raw_url = str(args.get("url") or "").strip()
            if raw_url:
                parsed_url = urlsplit(raw_url)
                scheme = (parsed_url.scheme or "").casefold()
                if scheme not in {"http", "https", "about", "data"}:
                    return PolicyDecision(
                        action="deny",
                        risk="critical",
                        rule_id="forbidden_browser_url_scheme",
                        reason=f"Browser navigation only allows http/https/about/data URLs (blocked: {scheme or 'unknown'}://).",
                        summary=f"{tool_name}({raw_url[:80]})",
                    )
                if scheme in {"http", "https"}:
                    host_low = (parsed_url.hostname or "").strip().casefold()
                    if host_low in {"169.254.169.254", "metadata.google.internal", "100.100.100.200"}:
                        return PolicyDecision(
                            action="deny",
                            risk="critical",
                            rule_id="forbidden_browser_ssrf",
                            reason=f"Browser navigation to cloud metadata host '{host_low}' is blocked.",
                            summary=f"{tool_name}({raw_url[:80]})",
                        )
                    if self._guard_port is not None:
                        clean_host = host_low.rstrip(".")
                        is_self_host = clean_host in {"localhost", "0.0.0.0", "::", "::1"} or clean_host.endswith(".localhost")
                        if not is_self_host:
                            try:
                                ip_obj = ipaddress.ip_address(clean_host)
                                if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
                                    ip_obj = ip_obj.ipv4_mapped
                                is_self_host = ip_obj.is_loopback or ip_obj.is_unspecified
                            except ValueError:
                                # Catch non-canonical integer / hex / octal / shorthand IPv4 loopback forms (e.g. 2130706433, 0x7f000001, 0177.0.0.1, 127.1)
                                parts = clean_host.split(".")
                                if clean_host and 1 <= len(parts) <= 4 and all(
                                    re.fullmatch(r"(?:0[xX][0-9a-fA-F]+|0[0-7]+|\d+)", p) for p in parts
                                ):
                                    try:
                                        nums = [
                                            int(p, 16)
                                            if p.lower().startswith("0x")
                                            else int(p, 8)
                                            if len(p) > 1 and p.startswith("0")
                                            else int(p, 10)
                                            for p in parts
                                        ]
                                        if len(nums) == 1:
                                            ip_int = nums[0]
                                            is_self_host = 0 <= ip_int <= 0xFFFFFFFF and (
                                                ip_int == 0 or (ip_int >> 24) == 127
                                            )
                                        elif len(nums) == 2:
                                            is_self_host = (nums[0] == 127 and 0 <= nums[1] <= 0xFFFFFF) or (
                                                nums[0] == 0 and nums[1] == 0
                                            )
                                        elif len(nums) == 3:
                                            is_self_host = (
                                                nums[0] == 127 and 0 <= nums[1] <= 0xFF and 0 <= nums[2] <= 0xFFFF
                                            ) or (nums[0] == 0 and nums[1] == 0 and nums[2] == 0)
                                        elif len(nums) == 4 and all(0 <= n <= 0xFF for n in nums):
                                            is_self_host = nums[0] == 127 or nums == [0, 0, 0, 0]
                                    except ValueError:
                                        pass
                        if is_self_host:
                            try:
                                parsed_port = parsed_url.port
                            except ValueError:
                                parsed_port = None
                            target_port = parsed_port if parsed_port is not None else (443 if scheme == "https" else 80)
                            if target_port == self._guard_port:
                                return PolicyDecision(
                                    action="deny",
                                    risk="critical",
                                    rule_id="forbidden_browser_guard_self",
                                    reason=(
                                        f"Browser navigation to WinMCP Guard's own local port ({self._guard_port}) is blocked."
                                    ),
                                    summary=f"{tool_name}({raw_url[:80]})",
                                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="medium",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks interactive browser control.",
                    summary=f"{tool_name}",
                )
            if self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="approval_all_browser",
                    reason="approval_all mode requires confirmation for browser interaction.",
                    summary=f"{tool_name}",
                )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="browser_interact_allowed",
                reason="Browser session/interaction allowed.",
                summary=f"{tool_name}",
            )

        # 12. Dynamic MCP / Remote admin
        if tool_name in DYNAMIC_MCP_ADMIN_TOOLS:
            action_val = str(args.get("action") or "")
            if action_val in {"list", "status", "inspect", "get"}:
                return PolicyDecision(
                    action="allow",
                    risk="low",
                    rule_id="mcp_manage_readonly",
                    reason="Read-only MCP/remote inspection.",
                    summary=f"{tool_name}(action={action_val})",
                )
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="deny",
                    risk="high",
                    rule_id="strict_readonly_block",
                    reason="Strict read-only mode blocks modifying MCP/remote servers.",
                    summary=f"{tool_name}(action={action_val})",
                )
            if self._config.mcp_manage_requires_approval or self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="critical",
                    rule_id="mcp_manage_approval",
                    reason="Registering or modifying external MCP servers can execute arbitrary binaries.",
                    summary=f"{tool_name}(action={action_val}, name={args.get('name')})",
                )
            return PolicyDecision(
                action="allow",
                risk="high",
                rule_id="mcp_manage_allowed",
                reason="MCP management allowed by policy.",
                summary=f"{tool_name}(action={action_val})",
            )

        if tool_name in DYNAMIC_MCP_CALL_TOOLS:
            nested = str(args.get("name") or "")
            if self._mode == "strict_readonly":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="strict_readonly_nested_mcp",
                    reason=f"Nested Dynamic MCP call requires confirmation in strict_readonly mode: {nested}",
                    summary=f"mcp_tool_call({nested})",
                )
            if self._mode == "approval_all":
                return PolicyDecision(
                    action="approve",
                    risk="medium",
                    rule_id="approval_all_nested_mcp",
                    reason=f"approval_all mode requires confirmation for nested MCP tool: {nested}",
                    summary=f"mcp_tool_call({nested})",
                )
            return PolicyDecision(
                action="allow",
                risk="medium",
                rule_id="nested_mcp_allowed",
                reason="Dynamic MCP tool call allowed.",
                summary=f"mcp_tool_call({nested})",
            )

        # 13. Unknown future tool -> fail-safe require approval!
        return PolicyDecision(
            action="approve",
            risk="high",
            rule_id="unknown_tool_approval",
            reason=f"Unclassified MCP tool '{tool_name}' requires manual confirmation (fail-safe).",
            summary=f"{tool_name}",
        )

    def _evaluate_shell(
        self,
        *,
        tool_name: str,
        command: str,
        cwd: str,
        is_interactive_input: bool = False,
        base: Path | None = None,
        cwd_untrusted: bool = False,
    ) -> PolicyDecision:
        short_cmd = (command.strip().splitlines()[0][:100] if command.strip() else "<empty>")

        # 1. CWD forbidden check
        cwd_reason = self.forbidden_reason(cwd, base=base)
        if cwd_reason:
            return PolicyDecision(
                action="deny",
                risk="critical",
                rule_id="forbidden_shell_cwd",
                reason=cwd_reason,
                summary=f"{tool_name}(cwd={cwd})",
                targets=(cwd,),
            )

        # 2. Catastrophic command hard deny
        for pattern in self._always_deny_res:
            if pattern.search(command):
                return PolicyDecision(
                    action="deny",
                    risk="critical",
                    rule_id="catastrophic_command_deny",
                    reason=f"Command matched catastrophic deny rule: {pattern.pattern}",
                    summary=f"{tool_name}: {short_cmd}",
                    targets=(cwd,),
                )

        # 3. Forbidden path references inside command text
        forbidden_ref = self._text_mentions_forbidden(command)
        if forbidden_ref:
            return PolicyDecision(
                action="deny",
                risk="critical",
                rule_id="forbidden_path_in_command",
                reason=forbidden_ref,
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 4. Strict read-only mode
        if self._mode == "strict_readonly":
            if (
                not is_interactive_input
                and self._config.auto_allow_readonly_commands
                and self._is_safe_readonly_command(command, strict=True)
            ):
                return PolicyDecision(
                    action="allow",
                    risk="low",
                    rule_id="strict_readonly_safe_cmd",
                    reason="Whitelisted read-only command allowed in strict_readonly mode.",
                    summary=f"{tool_name}: {short_cmd}",
                    targets=(cwd,),
                )
            return PolicyDecision(
                action="deny",
                risk="high",
                rule_id="strict_readonly_shell_block",
                reason="Strict read-only mode blocks mutating/unverified shell commands.",
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 4b. Turbo mode: smooth developer flow — only prompt on genuine system/registry/download-exec dangers!
        if self._mode == "turbo":
            if _TURBO_SYSTEM_APPROVAL_RE.search(command):
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="turbo_system_command_approval",
                    reason="System-level, registry, obfuscated, or download-and-execute command requires confirmation.",
                    summary=f"{tool_name}: {short_cmd}",
                    targets=(cwd,),
                )
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="turbo_shell_allowed",
                reason="Turbo mode allows developer shell commands outside forbidden zones.",
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 5. High-risk approval patterns (destructive / obfuscated / system / push)
        for pattern in self._approval_res:
            if pattern.search(command):
                return PolicyDecision(
                    action="approve",
                    risk="high",
                    rule_id="high_risk_command_approval",
                    reason=f"Command matched high-risk Windows rule: {pattern.pattern}",
                    summary=f"{tool_name}: {short_cmd}",
                    targets=(cwd,),
                )

        # 6. Safe whitelisted read-only command -> smooth UX (strict outside writable roots;
        # dev test/lint tools inside writable_roots continue to pass cleanly at step 9).
        if (
            not is_interactive_input
            and self._mode == "guarded_workspace"
            and self._config.auto_allow_readonly_commands
            and self._is_safe_readonly_command(command, strict=True)
        ):
            return PolicyDecision(
                action="allow",
                risk="low",
                rule_id="readonly_shell_allowed",
                reason="Whitelisted single-step read-only command.",
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 7. Outside writable roots (or untrusted chained cd in batch) -> require approval
        if self._config.shell_outside_writable_requires_approval and (
            cwd_untrusted or not self.is_writable_path(cwd, base=base)
        ):
            reason_msg = (
                "Previous batch step changed directory via chained/dynamic cd; confirmation required."
                if cwd_untrusted
                else f"Shell execution outside writable_roots requires approval (cwd={cwd})."
            )
            return PolicyDecision(
                action="approve",
                risk="high",
                rule_id="shell_outside_writable_root",
                reason=reason_msg,
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 8. approval_all or interactive shell_send
        if self._mode == "approval_all" or is_interactive_input:
            return PolicyDecision(
                action="approve",
                risk="medium",
                rule_id="shell_approval_required",
                reason="Shell input/command requires confirmation under current policy.",
                summary=f"{tool_name}: {short_cmd}",
                targets=(cwd,),
            )

        # 9. Non-destructive developer command inside a whitelisted writable workspace
        return PolicyDecision(
            action="allow",
            risk="medium",
            rule_id="workspace_shell_allowed",
            reason="Command inside writable workspace with no high-risk signals.",
            summary=f"{tool_name}: {short_cmd}",
            targets=(cwd,),
        )
