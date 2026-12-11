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
from .event_bus import EventBus
from .everything import EverythingClient
from .policy import PolicyEngine
from .task_store import TaskContinuityStore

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
    "task_begin": {
        "name": "task_begin",
        "description": (
            "Start or resume tracking a multi-step long task on the user's local WinMCP Guard console. "
            "Registers the goal, ordered step checklist, and initial focus so the user sees live progress "
            "and future chats can seamlessly resume if the web context resets or times out."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Short task title (e.g. '重构登录模块并补测试')."},
                "goal": {"type": "string", "description": "Clear goal and completion criteria."},
                "steps": {
                    "type": "array",
                    "description": "Ordered step titles (strings or {title, status, note} objects).",
                    "items": {
                        "anyOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "status": {
                                        "type": "string",
                                        "enum": ["pending", "in_progress", "done", "blocked", "skipped"],
                                    },
                                    "note": {"type": "string"},
                                },
                                "required": ["title"],
                            },
                        ]
                    },
                },
                "workspace": {"type": "string", "description": "Optional primary project/workspace directory."},
                "focus": {"type": "string", "description": "Short phrase describing what you are doing right now."},
                "task_id": {"type": "string", "description": "Optional existing task_id to reopen/update."},
            },
            "required": ["title"],
        },
        "annotations": {
            "title": "Begin Long Task Plan",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    "task_report": {
        "name": "task_report",
        "description": (
            "Stream a live human-readable progress update to the user's local WinMCP Guard desktop console "
            "(like Antigravity's live step/progress updates) while you keep working across tool waves. "
            "Also persists verified facts, ruled-out paths, decisions, touched files, and next action into "
            "working memory so long tasks never lose context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "report": {
                    "type": "string",
                    "description": "1-3 concise sentences telling the user what was just verified/changed and what happens next.",
                },
                "focus": {"type": "string", "description": "Current live focus phrase (3-12 words)."},
                "steps": {
                    "type": "array",
                    "description": "Optional updated full step list ({title, status, note}).",
                    "items": {
                        "anyOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "properties": {
                                    "title": {"type": "string"},
                                    "status": {
                                        "type": "string",
                                        "enum": ["pending", "in_progress", "done", "blocked", "skipped"],
                                    },
                                    "note": {"type": "string"},
                                },
                                "required": ["title"],
                            },
                        ]
                    },
                },
                "step_index": {"type": "integer", "description": "Optional 1-based step index to update without resending all steps."},
                "step_status": {
                    "type": "string",
                    "enum": ["pending", "in_progress", "done", "blocked", "skipped"],
                    "description": "New status for step_index.",
                },
                "step_note": {"type": "string", "description": "Optional short note for step_index."},
                "facts": {"type": "array", "items": {"type": "string"}, "description": "Newly verified facts to remember."},
                "ruled_out": {"type": "array", "items": {"type": "string"}, "description": "Hypotheses or approaches already ruled out."},
                "decisions": {"type": "array", "items": {"type": "string"}, "description": "Key technical or user decisions locked in."},
                "touched_files": {"type": "array", "items": {"type": "string"}, "description": "Files read/edited that matter for handoff."},
                "blockers": {"type": "array", "items": {"type": "string"}, "description": "Current blockers or errors encountered."},
                "clear_blockers": {"type": "boolean", "default": False, "description": "Clear previous blockers once resolved."},
                "next_action": {"type": "string", "description": "Immediate next action if another turn/chat resumes here."},
                "kind": {
                    "type": "string",
                    "enum": ["progress", "checkpoint", "blocker"],
                    "default": "progress",
                },
                "notify": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also send a Windows desktop toast (use sparingly for blockers or major milestones).",
                },
                "task_id": {"type": "string", "description": "Optional target task_id (defaults to active task)."},
            },
        },
        "annotations": {
            "title": "Stream Live Task Progress",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
    "task_context": {
        "name": "task_context",
        "description": (
            "Manage long-task continuity across web chat resets or timeouts: "
            "action='resume' retrieves a compact high-density handoff brief of the active task; "
            "action='checkpoint' saves a clean milestone snapshot & Markdown handoff sheet; "
            "action='complete' marks the task done; action='list' lists recent tasks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["resume", "checkpoint", "complete", "list"],
                    "default": "resume",
                },
                "task_id": {"type": "string", "description": "Optional task_id (defaults to current active task)."},
                "summary": {"type": "string", "description": "Optional summary for checkpoint or complete."},
                "next_action": {"type": "string", "description": "Optional next action to record in checkpoint."},
                "limit": {"type": "integer", "default": 15, "description": "Max tasks to return for action='list'."},
                "include_handoff": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include full Markdown handoff_prompt in action='resume' (omitted by default to save context tokens).",
                },
            },
        },
        "annotations": {
            "title": "Task Continuity & Handoff Context",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    "console_say": {
        "name": "console_say",
        "description": (
            "Speak directly to the user as a live chat bubble inside their local WinMCP Guard desktop console "
            "(visible in <50ms even while the web UI is still running a tool loop). "
            "Use this to answer live console questions, reply immediately when paused/interrupted by the user, "
            "share conversational thoughts, or tell a requested joke. Calling this also unlocks a reply-required gate."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "Natural conversational reply shown directly to the user in the desktop console.",
                },
                "notify": {
                    "type": "boolean",
                    "default": False,
                    "description": "Optionally also pop a Windows Toast notification.",
                },
                "task_id": {
                    "type": "string",
                    "description": "Optional target task_id (defaults to current active task or auto-creates a live chat).",
                },
            },
            "required": ["message"],
        },
        "annotations": {
            "title": "Reply Directly in Local Desktop Console",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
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

    def __init__(
        self,
        config: GuardConfig,
        policy: PolicyEngine,
        *,
        task_store: TaskContinuityStore | None = None,
        event_bus: EventBus | None = None,
    ):
        self._config = config
        self._policy = policy
        self._tasks = task_store
        self._event_bus = event_bus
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
        if self._tasks is not None:
            schemas.append(NATIVE_TOOL_SCHEMAS["task_begin"])
            schemas.append(NATIVE_TOOL_SCHEMAS["task_report"])
            schemas.append(NATIVE_TOOL_SCHEMAS["task_context"])
            schemas.append(NATIVE_TOOL_SCHEMAS["console_say"])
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
        if tool_name in {"task_begin", "task_report", "task_context", "console_say"}:
            return self._tasks is not None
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
            guard_info: dict[str, Any] = {
                "policy_mode": self._policy.mode,
                "default_workspace": str(self._policy.default_workspace),
                "writable_roots": [str(p) for p in self._policy.writable_roots],
                "session_writable_roots": [str(p) for p in self._policy.session_writable_roots],
                "read_scope": "whole_pc_except_forbidden_zones",
                "native_tools": [s["name"] for s in self.enabled_tool_schemas()],
            }
            if self._tasks is not None:
                active = self._tasks.active_task_summary()
                guard_info["active_task"] = active
                guard_info["pending_user_notes_count"] = len(self._tasks.pending_user_notes())
                if active and active.get("status") == "active":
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
            task = self._tasks.begin_task(
                title=title,
                goal=str(args.get("goal") or ""),
                steps=args.get("steps") if isinstance(args.get("steps"), list) else None,
                workspace=str(args.get("workspace") or ""),
                focus=str(args.get("focus") or ""),
                task_id=str(args.get("task_id") or "") or None,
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
            if bool(args.get("notify", False)) and self._config.native_tools.desktop_notify.enabled:
                now = time.monotonic()
                if now - self._last_notify_ts >= 2.0:
                    self._last_notify_ts = now
                    level = "warning" if args.get("blockers") or args.get("kind") == "blocker" else "info"
                    send_windows_toast(
                        f"任务进展 · {task['title']}",
                        report_text or task["focus"] or "已更新任务进度",
                        app_id=self._config.native_tools.desktop_notify.app_id,
                        level=level,
                    )
            return {
                "ok": True,
                "task_id": task["task_id"],
                "focus": task["focus"],
                "progress": task["progress"],
                "steps": task["steps"],
                "blockers": task["blockers"],
                "next_action": task["next_action"],
            }

        if tool_name == "task_context" and self._tasks is not None:
            action = str(args.get("action") or "resume").strip().lower()
            tid = str(args.get("task_id") or "") or None
            if action == "list":
                limit = max(1, min(int(args.get("limit") or 15), 40))
                return {"ok": True, "tasks": self._tasks.list_tasks(limit=limit)}
            if action == "checkpoint":
                res = self._tasks.checkpoint_task(
                    task_id=tid,
                    summary=str(args.get("summary") or ""),
                    next_action=str(args["next_action"]) if "next_action" in args and args["next_action"] is not None else None,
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
                res = self._tasks.complete_task(task_id=tid, summary=str(args.get("summary") or ""))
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
            )

        if tool_name == "console_say" and self._tasks is not None:
            message = str(args.get("message") or "").strip()
            if not message:
                return {"ok": False, "error": "message is required"}
            tid = str(args.get("task_id") or "") or None
            res = self._tasks.record_ai_reply(message, task_id=tid)
            if self._event_bus is not None:
                self._event_bus.emit(
                    kind="task",
                    tool="console_say",
                    outcome="info",
                    risk="low",
                    summary="Gemini 在控制台回复了消息",
                    detail=message[:200],
                )
            if bool(args.get("notify", False)) and self._config.native_tools.desktop_notify.enabled:
                now = time.monotonic()
                if now - self._last_notify_ts >= 2.0:
                    self._last_notify_ts = now
                    send_windows_toast(
                        "Gemini 控制台回复",
                        message[:280],
                        app_id=self._config.native_tools.desktop_notify.app_id,
                        level="info",
                    )
            return res

        return {"ok": False, "error": f"Unknown native tool: {tool_name}"}
