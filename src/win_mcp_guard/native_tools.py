from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from .config import GuardConfig
from .everything import EverythingClient
from .policy import PolicyEngine

NATIVE_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "everything_search": {
        "name": "everything_search",
        "description": (
            "Ultra-fast whole-PC file & folder search powered by Windows Everything index "
            "(milliseconds instead of slow recursive PowerShell scans). Results inside "
            "WinMCP Guard forbidden zones are automatically filtered out."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query (supports Everything syntax like 'ext:py foo', filename fragments, or regex when regex=true).",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results to return (default 50, max 200).",
                    "default": 50,
                },
                "path_prefix": {
                    "type": "string",
                    "description": "Optional directory prefix to scope search, e.g. 'D:\\CTF'.",
                },
                "extensions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional file extensions without dot, e.g. ['py', 'md'].",
                },
                "regex": {
                    "type": "boolean",
                    "description": "Interpret query as regular expression.",
                    "default": False,
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Match case.",
                    "default": False,
                },
                "files_only": {
                    "type": "boolean",
                    "description": "Return only files.",
                    "default": False,
                },
                "folders_only": {
                    "type": "boolean",
                    "description": "Return only folders.",
                    "default": False,
                },
            },
            "required": ["query"],
        },
        "annotations": {
            "title": "Everything Whole-PC Search",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    "desktop_notify": {
        "name": "desktop_notify",
        "description": (
            "Send a native Windows Toast desktop notification to alert the user when a long "
            "Gemini Task finishes, hits a blocker, or needs human input."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short notification title (max 80 chars).",
                },
                "message": {
                    "type": "string",
                    "description": "Notification body text (max 300 chars).",
                },
                "level": {
                    "type": "string",
                    "enum": ["info", "success", "warning", "urgent"],
                    "description": "Visual severity hint.",
                    "default": "info",
                },
            },
            "required": ["title", "message"],
        },
        "annotations": {
            "title": "Windows Desktop Toast Notification",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    "machine_profile": {
        "name": "machine_profile",
        "description": (
            "Read the user's curated local machine profile (common workspaces, toolchains, "
            "coding conventions, and current WinMCP Guard security boundaries) so a fresh "
            "Gemini Task immediately understands this PC."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "section": {
                    "type": "string",
                    "description": "Optional top-level section name to return instead of the full profile.",
                },
            },
        },
        "annotations": {
            "title": "Local Machine Environment Profile",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
}


def send_windows_toast(title: str, message: str, *, app_id: str = "WinMCP Guard", level: str = "info") -> dict[str, Any]:
    prefix = {
        "info": "",
        "success": "[Done] ",
        "warning": "[Warning] ",
        "urgent": "[Action Needed] ",
    }.get(level, "")
    clean_title = (prefix + title.strip())[:100] or "WinMCP Guard"
    clean_msg = message.strip()[:350] or "(empty message)"

    if sys.platform != "win32":
        return {"ok": True, "backend": "noop_non_windows", "title": clean_title, "message": clean_msg}

    try:
        from winotify import Notification, audio

        toast = Notification(
            app_id=app_id,
            title=clean_title,
            msg=clean_msg,
            duration="long" if level in {"warning", "urgent"} else "short",
        )
        if level in {"warning", "urgent"}:
            toast.set_audio(audio.Reminder, loop=False)
        else:
            toast.set_audio(audio.Default, loop=False)
        toast.show()
        return {"ok": True, "backend": "winotify", "title": clean_title, "message": clean_msg}
    except Exception as exc:
        # Fallback to WinRT Toast via PowerShell
        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
            "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
            "[Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
            "$nodes = $tpl.GetElementsByTagName('text');"
            "$nodes.Item(0).AppendChild($tpl.CreateTextNode($env:WMG_TOAST_TITLE)) > $null;"
            "$nodes.Item(1).AppendChild($tpl.CreateTextNode($env:WMG_TOAST_MSG)) > $null;"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl);"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:WMG_TOAST_APP).Show($toast);"
        )
        env = os.environ.copy()
        env["WMG_TOAST_TITLE"] = clean_title
        env["WMG_TOAST_MSG"] = clean_msg
        env["WMG_TOAST_APP"] = app_id
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                env=env,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            if proc.returncode == 0:
                return {"ok": True, "backend": "powershell_winrt", "title": clean_title, "message": clean_msg}
            return {
                "ok": False,
                "backend": "failed",
                "error": f"winotify failed ({exc}); fallback exited {proc.returncode}: {proc.stderr.strip()[:200]}",
            }
        except Exception as fb_exc:
            return {"ok": False, "backend": "failed", "error": f"winotify={exc}; fallback={fb_exc}"}


class NativeToolsRegistry:
    """Executes WinMCP Guard's injected native Windows MCP tools."""

    def __init__(self, config: GuardConfig, policy: PolicyEngine):
        self._config = config
        self._policy = policy
        self._everything = EverythingClient(config.native_tools.everything, policy)
        self._last_notify_ts = 0.0
        self._toolchain_cache: dict[str, str | None] | None = None

    def enabled_tool_schemas(self) -> list[dict[str, Any]]:
        if not self._config.native_tools.enabled:
            return []
        schemas: list[dict[str, Any]] = []
        if self._config.native_tools.everything.enabled:
            schemas.append(NATIVE_TOOL_SCHEMAS["everything_search"])
        if self._config.native_tools.desktop_notify.enabled:
            schemas.append(NATIVE_TOOL_SCHEMAS["desktop_notify"])
        if self._config.native_tools.machine_profile.enabled:
            schemas.append(NATIVE_TOOL_SCHEMAS["machine_profile"])
        return schemas

    def handles(self, tool_name: str) -> bool:
        if not self._config.native_tools.enabled:
            return False
        if tool_name == "everything_search":
            return self._config.native_tools.everything.enabled
        if tool_name == "desktop_notify":
            return self._config.native_tools.desktop_notify.enabled
        if tool_name == "machine_profile":
            return self._config.native_tools.machine_profile.enabled
        return False

    def _detect_toolchains(self) -> dict[str, str | None]:
        if self._toolchain_cache is not None:
            return self._toolchain_cache
        tools = ["python", "git", "node", "npm", "pnpm", "uv", "rg", "docker", "cloudflared", "code"]
        self._toolchain_cache = {name: shutil.which(name) for name in tools}
        return self._toolchain_cache

    def _load_profile_yaml(self) -> tuple[dict[str, Any], str]:
        cfg_path = self._config.resolve_local_path(self._config.native_tools.machine_profile.profile_path)
        if not cfg_path.exists():
            example = cfg_path.with_name("profile.example.yaml")
            if example.exists():
                cfg_path = example
            else:
                return {}, ""
        try:
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                return {}, str(cfg_path)
            return data, str(cfg_path)
        except Exception:
            return {}, str(cfg_path)

    async def call(self, tool_name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments or {}

        if tool_name == "everything_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return {"ok": False, "error": "query is required"}
            max_results = int(args.get("max_results") or self._config.native_tools.everything.max_results)
            max_results = max(1, min(max_results, 200))
            return await self._everything.search_async(
                query=query,
                max_results=max_results,
                path_prefix=args.get("path_prefix"),
                extensions=args.get("extensions"),
                regex=bool(args.get("regex", False)),
                case_sensitive=bool(args.get("case_sensitive", False)),
                files_only=bool(args.get("files_only", False)),
                folders_only=bool(args.get("folders_only", False)),
            )

        if tool_name == "desktop_notify":
            now = time.monotonic()
            if now - self._last_notify_ts < 2.0:
                return {
                    "ok": False,
                    "error": "Rate-limited: wait at least 2 seconds between desktop notifications.",
                }
            self._last_notify_ts = now
            title = str(args.get("title") or "WinMCP Guard")
            message = str(args.get("message") or "")
            level = str(args.get("level") or "info")
            return send_windows_toast(
                title,
                message,
                app_id=self._config.native_tools.desktop_notify.app_id,
                level=level,
            )

        if tool_name == "machine_profile":
            user_profile, source_path = self._load_profile_yaml()
            full_payload: dict[str, Any] = {
                "os": {
                    "system": platform.system(),
                    "release": platform.release(),
                    "version": platform.version(),
                    "machine": platform.machine(),
                },
                "guard": {
                    "policy_mode": self._policy.mode,
                    "default_workspace": str(self._policy.default_workspace),
                    "writable_roots": [str(p) for p in self._policy.writable_roots],
                    "session_writable_roots": [str(p) for p in self._policy.session_writable_roots],
                    "read_scope": "whole_pc_except_forbidden_zones",
                    "native_tools": [s["name"] for s in self.enabled_tool_schemas()],
                },
                "toolchains": self._detect_toolchains(),
                "profile_source": Path(source_path).name if source_path else None,
                "user_profile": user_profile,
            }
            section = args.get("section")
            if section:
                key = str(section)
                if key in full_payload:
                    return {"ok": True, "section": key, "data": full_payload[key]}
                if key in user_profile:
                    return {"ok": True, "section": key, "data": user_profile[key]}
                return {
                    "ok": False,
                    "error": f"Unknown section '{key}'. Available: {list(full_payload.keys()) + list(user_profile.keys())}",
                }
            return {"ok": True, "data": full_payload}

        return {"ok": False, "error": f"Unknown native tool: {tool_name}"}
