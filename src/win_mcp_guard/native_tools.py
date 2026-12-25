from __future__ import annotations

import asyncio
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from .config import GuardConfig
from .event_bus import EventBus
from .everything import EverythingClient
from .policy import PolicyEngine
from .task_store import TaskContinuityStore
from .tool_controls import ToolControls
from .tool_types import CURRENT_SESSION_ID, CURRENT_SESSION_WORKSPACE

NATIVE_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "everything_search": {
        "name": "everything_search",
        "description": "Fast whole-PC search via Windows Everything index (excludes .venv/__pycache__/node_modules/.git by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer", "default": 50},
                "path_prefix": {"type": "string"},
                "extensions": {"type": "array", "items": {"type": "string"}},
                "regex": {"type": "boolean", "default": False},
                "case_sensitive": {"type": "boolean", "default": False},
                "files_only": {"type": "boolean", "default": False},
                "folders_only": {"type": "boolean", "default": False},
                "exclude_noise": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    "desktop_notify": {
        "name": "desktop_notify",
        "description": "Send a Windows Toast desktop notification for milestones, blockers, or user alerts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "message": {"type": "string"},
                "level": {"type": "string", "enum": ["info", "success", "warning", "urgent"], "default": "info"},
            },
            "required": ["title", "message"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    "machine_profile": {
        "name": "machine_profile",
        "description": "Read local PC profile (workspaces, toolchains, conventions, guard boundaries).",
        "inputSchema": {
            "type": "object",
            "properties": {"section": {"type": "string", "description": "Optional top-level section name."}},
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    "task_begin": {
        "name": "task_begin",
        "description": "Start or reopen a tracked multi-step task with goal, steps (strings or {title,status,note}), and focus.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "steps": {"type": "array"},
                "workspace": {"type": "string"},
                "focus": {"type": "string"},
                "task_id": {"type": "string"},
            },
            "required": ["title"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    "task_report": {
        "name": "task_report",
        "description": "Stream progress update to console and save facts, decisions, and next action.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "report": {"type": "string"},
                "focus": {"type": "string"},
                "steps": {"type": "array"},
                "step_index": {"type": "integer", "minimum": 1, "description": "1-based step index."},
                "step_status": {"type": "string", "enum": ["pending", "in_progress", "done", "blocked", "skipped"]},
                "step_note": {"type": "string"},
                "facts": {"type": "array", "items": {"type": "string"}},
                "ruled_out": {"type": "array", "items": {"type": "string"}},
                "decisions": {"type": "array", "items": {"type": "string"}},
                "touched_files": {"type": "array", "items": {"type": "string"}},
                "blockers": {"type": "array", "items": {"type": "string"}},
                "clear_blockers": {"type": "boolean", "default": False},
                "next_action": {"type": "string"},
                "kind": {"type": "string", "enum": ["progress", "checkpoint", "blocker"], "default": "progress"},
                "notify": {"type": "boolean", "default": False},
                "task_id": {"type": "string"},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    "task_context": {
        "name": "task_context",
        "description": "Manage cross-chat continuity and session isolation: resume, checkpoint, complete, list, or bind_workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["resume", "checkpoint", "complete", "list", "bind_workspace"],
                    "default": "resume",
                },
                "task_id": {"type": "string"},
                "workspace": {"type": "string"},
                "summary": {"type": "string"},
                "next_action": {"type": "string"},
                "limit": {"type": "integer", "default": 15},
                "include_handoff": {"type": "boolean", "default": False},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    "console_say": {
        "name": "console_say",
        "description": "Reply directly to the user in the local console chat bubble and unlock reply-gate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {"type": "string"},
                "notify": {"type": "boolean", "default": False},
                "task_id": {"type": "string"},
            },
            "required": ["message"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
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

    def __init__(
        self,
        config: GuardConfig,
        policy: PolicyEngine,
        *,
        task_store: TaskContinuityStore | None = None,
        event_bus: EventBus | None = None,
        tool_controls: ToolControls | None = None,
    ):
        self.tool_controls = tool_controls or ToolControls(config, tasks_available=task_store is not None)
        self._config = config
        self._policy = policy
        self._tasks = task_store
        self._event_bus = event_bus
        self._everything = EverythingClient(config.native_tools.everything, policy)
        self._last_notify_ts = 0.0
        self._notify_lock = threading.Lock()
        self._toolchain_cache: dict[str, str | None] | None = None
        self._profile_cache: tuple[Path, int, dict[str, Any]] | None = None

    def all_tool_schemas(self) -> list[dict[str, Any]]:
        return list(NATIVE_TOOL_SCHEMAS.values())

    def enabled_tool_schemas(self) -> list[dict[str, Any]]:
        return self.tool_controls.filter_schemas(self.all_tool_schemas())

    def handles(self, tool_name: str) -> bool:
        return tool_name in NATIVE_TOOL_SCHEMAS and self.tool_controls.is_enabled(tool_name)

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
            mtime_ns = cfg_path.stat().st_mtime_ns
            if (
                self._profile_cache is not None
                and self._profile_cache[0] == cfg_path
                and self._profile_cache[1] == mtime_ns
            ):
                return self._profile_cache[2], str(cfg_path)
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                data = {}
            self._profile_cache = (cfg_path, mtime_ns, data)
            return data, str(cfg_path)
        except Exception:
            return {}, str(cfg_path)

    def _dispatch_toast(self, title: str, message: str, *, level: str = "info") -> dict[str, Any]:
        app_id = self._config.native_tools.desktop_notify.app_id
        if self._config.native_tools.desktop_notify.fire_and_forget:
            threading.Thread(
                target=send_windows_toast,
                args=(title, message),
                kwargs={"app_id": app_id, "level": level},
                name="wmg-toast",
                daemon=True,
            ).start()
            return {
                "ok": True,
                "backend": "async",
                "title": title.strip()[:100] or "WinMCP Guard",
                "message": message.strip()[:350] or "(empty message)",
            }
        return send_windows_toast(title, message, app_id=app_id, level=level)

    async def call(self, tool_name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        try:
            if not self.handles(tool_name):
                return {"ok": False, "error": f"Tool '{tool_name}' is disabled"}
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
                    exclude_noise=bool(args.get("exclude_noise", True)),
                )

            return await asyncio.to_thread(self._call_sync, tool_name, args)
        except Exception as exc:
            return {
                "ok": False,
                "error": f"Native tool '{tool_name}' failed: {type(exc).__name__}: {exc}",
            }

    def _call_sync(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "desktop_notify":
            with self._notify_lock:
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
            return self._dispatch_toast(title, message, level=level)

        sid = CURRENT_SESSION_ID.get()
        session_ws = CURRENT_SESSION_WORKSPACE.get()

        if tool_name == "machine_profile":
            user_profile, source_path = self._load_profile_yaml()
            guard_info: dict[str, Any] = {
                "policy_mode": self._policy.mode,
                "default_workspace": str(self._policy.default_workspace),
                "writable_roots": [str(p) for p in self._policy.writable_roots],
                "session_writable_roots": [str(p) for p in self._policy.session_writable_roots],
                "read_scope": "whole_pc_except_forbidden_zones",
                "native_tools": [s["name"] for s in self.enabled_tool_schemas()],
            }
            if session_ws is not None:
                guard_info["session_workspace"] = str(session_ws)
            if self._tasks is not None:
                active = self._tasks.active_task_summary(session_id=sid)
                guard_info["active_task"] = active
                guard_info["pending_user_notes_count"] = len(self._tasks.pending_user_notes(session_id=sid))
                if active and active.get("status") == "active" and self.handles("task_context"):
                    guard_info["continuity_hint"] = (
                        f"Active task '{active['title']}' ({active['task_id']}) is in progress. "
                        "Call task_context(action='resume') to restore full compact working memory."
                    )
            full_payload: dict[str, Any] = {
                "os": {
                    "system": platform.system(),
                    "release": platform.release(),
                    "version": platform.version(),
                    "machine": platform.machine(),
                },
                "guard": guard_info,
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

        if tool_name == "task_begin" and self._tasks is not None:
            title = str(args.get("title") or "").strip()
            if not title:
                return {"ok": False, "error": "title is required"}
            raw_ws = str(args.get("workspace") or "").strip()
            resolved_ws = ""
            if raw_ws:
                _, res_ws_path = self._policy.resolve_tool_paths(raw_ws, base=session_ws)
                if self._policy.is_forbidden_path(str(res_ws_path)):
                    return {"ok": False, "error": f"Workspace path is forbidden: {res_ws_path}"}
                resolved_ws = str(res_ws_path)
            task = self._tasks.begin_task(
                title=title,
                goal=str(args.get("goal") or ""),
                steps=args.get("steps") if isinstance(args.get("steps"), list) else None,
                workspace=resolved_ws,
                focus=str(args.get("focus") or ""),
                task_id=str(args.get("task_id") or "") or None,
                session_id=sid,
            )
            if self._event_bus is not None:
                self._event_bus.emit(
                    kind="task",
                    tool="task_begin",
                    outcome="info",
                    risk="low",
                    summary=f"开始任务：{task['title']}",
                    detail=f"id={task['task_id']}, steps={len(task['steps'])}",
                )
            return {
                "ok": True,
                "task_id": task["task_id"],
                "title": task["title"],
                "workspace": task["workspace"],
                "focus": task["focus"],
                "progress": task["progress"],
                "steps": task["steps"],
            }

        if tool_name == "task_report" and self._tasks is not None:
            raw_step_idx = args.get("step_index")
            step_index = int(raw_step_idx) if raw_step_idx is not None else None
            task = self._tasks.report_progress(
                report=str(args.get("report") or ""),
                focus=str(args.get("focus") or ""),
                steps=args.get("steps") if isinstance(args.get("steps"), list) else None,
                step_index=step_index,
                step_status=str(args.get("step_status") or "") or None,
                step_note=str(args["step_note"]) if "step_note" in args and args["step_note"] is not None else None,
                facts=args.get("facts"),
                ruled_out=args.get("ruled_out"),
                decisions=args.get("decisions"),
                touched_files=args.get("touched_files"),
                blockers=args.get("blockers"),
                clear_blockers=bool(args.get("clear_blockers", False)),
                next_action=str(args["next_action"]) if "next_action" in args and args["next_action"] is not None else None,
                kind=str(args.get("kind") or "progress"),
                task_id=str(args.get("task_id") or "") or None,
                session_id=sid,
            )
            report_text = str(args.get("report") or task.get("focus") or "")
            if self._event_bus is not None:
                self._event_bus.emit(
                    kind="task",
                    tool="task_report",
                    outcome="info",
                    risk="low",
                    summary=f"[{task['progress']['done']}/{task['progress']['total']}] {task['focus'] or task['title']}",
                    detail=report_text[:220],
                )
            if bool(args.get("notify", False)) and self.handles("desktop_notify"):
                should_toast = False
                with self._notify_lock:
                    now = time.monotonic()
                    if now - self._last_notify_ts >= 2.0:
                        self._last_notify_ts = now
                        should_toast = True
                if should_toast:
                    level = "warning" if args.get("blockers") or args.get("kind") == "blocker" else "info"
                    self._dispatch_toast(
                        f"任务进展 · {task['title']}",
                        report_text or task["focus"] or "已更新任务进度",
                        level=level,
                    )
            out: dict[str, Any] = {
                "ok": True,
                "task_id": task["task_id"],
                "focus": task["focus"],
                "progress": task["progress"],
                "steps": task["steps"],
                "blockers": task["blockers"],
                "next_action": task["next_action"],
            }
            if task.get("step_warning"):
                out["warning"] = task["step_warning"]
            return out

        if tool_name == "task_context" and self._tasks is not None:
            action = str(args.get("action") or "resume").strip().lower()
            tid = str(args.get("task_id") or "") or None
            if action == "list":
                limit = max(1, min(int(args.get("limit") or 15), 40))
                masked_sessions = []
                for s in self._tasks.list_sessions():
                    raw_sid = str(s.get("session_id") or "")
                    masked = (raw_sid[:8] + "...") if len(raw_sid) > 8 else raw_sid
                    masked_sessions.append({
                        **s,
                        "session_id": masked,
                        "is_current": bool(sid and raw_sid == sid),
                    })
                return {"ok": True, "tasks": self._tasks.list_tasks(limit=limit), "sessions": masked_sessions}
            if action == "bind_workspace":
                if not sid:
                    return {
                        "ok": False,
                        "error": "No Mcp-Session-Id on this request; workspace binding requires an initialized MCP session.",
                    }
                raw_ws = str(args.get("workspace") or "").strip()
                if not raw_ws:
                    self._tasks.bind_session_workspace(sid, "")
                    return {
                        "ok": True,
                        "session_id": sid,
                        "workspace": str(self._policy.default_workspace),
                        "reset_to_default": True,
                    }
                _, res_ws_path = self._policy.resolve_tool_paths(raw_ws, base=session_ws)
                if self._policy.is_forbidden_path(str(res_ws_path)):
                    return {"ok": False, "error": f"Workspace path is forbidden: {res_ws_path}"}
                if not res_ws_path.exists() or not res_ws_path.is_dir():
                    return {"ok": False, "error": f"Workspace directory not found: {res_ws_path}"}
                return self._tasks.bind_session_workspace(sid, res_ws_path)
            if action == "checkpoint":
                res = self._tasks.checkpoint_task(
                    task_id=tid,
                    summary=str(args.get("summary") or ""),
                    next_action=str(args["next_action"]) if "next_action" in args and args["next_action"] is not None else None,
                    session_id=sid,
                )
                if res.get("ok") and self._event_bus is not None:
                    t = res["task"]
                    self._event_bus.emit(
                        kind="task",
                        tool="task_context",
                        outcome="info",
                        risk="low",
                        summary=f"已保存交接快照：{t['title']}",
                        detail=res.get("handoff_file", ""),
                    )
                return res
            if action == "complete":
                res = self._tasks.complete_task(task_id=tid, summary=str(args.get("summary") or ""), session_id=sid)
                if res.get("ok") and self._event_bus is not None:
                    t = res["task"]
                    self._event_bus.emit(
                        kind="task",
                        tool="task_context",
                        outcome="approved",
                        risk="low",
                        summary=f"任务已完成：{t['title']}",
                        detail=str(args.get("summary") or "")[:200],
                    )
                return res
            return self._tasks.get_resume_brief(
                task_id=tid,
                include_handoff=bool(args.get("include_handoff", False)),
                session_id=sid,
            )

        if tool_name == "console_say" and self._tasks is not None:
            message = str(args.get("message") or "").strip()
            if not message:
                return {"ok": False, "error": "message is required"}
            tid = str(args.get("task_id") or "") or None
            res = self._tasks.record_ai_reply(message, task_id=tid, session_id=sid)
            if self._event_bus is not None:
                self._event_bus.emit(
                    kind="task",
                    tool="console_say",
                    outcome="info",
                    risk="low",
                    summary="Gemini 在控制台回复了消息",
                    detail=message[:200],
                )
            if bool(args.get("notify", False)) and self.handles("desktop_notify"):
                should_toast = False
                with self._notify_lock:
                    now = time.monotonic()
                    if now - self._last_notify_ts >= 2.0:
                        self._last_notify_ts = now
                        should_toast = True
                if should_toast:
                    self._dispatch_toast(
                        "Gemini 控制台回复",
                        message[:280],
                        level="info",
                    )
            return res

        return {"ok": False, "error": f"Unknown native tool: {tool_name}"}
