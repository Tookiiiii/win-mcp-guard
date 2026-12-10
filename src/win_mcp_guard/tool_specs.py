from __future__ import annotations

from dataclasses import dataclass

from .config import GuardConfig

Action = str


@dataclass(frozen=True)
class ToolSpec:
    name: str
    action: Action
    requires_approval: bool = False
    spill_exempt: bool = False


CORE_TOOL_SPECS: dict[str, ToolSpec] = {
    "read_file": ToolSpec("read_file", "read", spill_exempt=True),
    "write_file": ToolSpec("write_file", "edit"),
    "edit_file": ToolSpec("edit_file", "edit", spill_exempt=True),
    "run_command": ToolSpec("run_command", "shell", spill_exempt=True),
    "find_files": ToolSpec("find_files", "read"),
    "grep_search": ToolSpec("grep_search", "read"),
    "context": ToolSpec("context", "read"),
    "task_begin": ToolSpec("task_begin", "task", spill_exempt=True),
    "task_report": ToolSpec("task_report", "task", spill_exempt=True),
    "task_context": ToolSpec("task_context", "task", spill_exempt=True),
    "console_say": ToolSpec("console_say", "task", spill_exempt=True),
    "manage_task": ToolSpec("manage_task", "task"),
}

PACK_TOOL_SPECS: dict[str, ToolSpec] = {
    "everything_search": ToolSpec("everything_search", "read"),
    "image_view": ToolSpec("image_view", "read"),
    "gui_state": ToolSpec("gui_state", "read"),
    "gui_action": ToolSpec("gui_action", "read", requires_approval=True),
    "run_python": ToolSpec("run_python", "read", requires_approval=True),
    "browser_open": ToolSpec("browser_open", "browser"),
    "browser_snapshot": ToolSpec("browser_snapshot", "read"),
    "browser_act": ToolSpec("browser_act", "browser"),
    "browser_close": ToolSpec("browser_close", "browser"),
}

ALL_TOOL_SPECS = {**CORE_TOOL_SPECS, **PACK_TOOL_SPECS}


def spec_for(name: str) -> ToolSpec | None:
    return ALL_TOOL_SPECS.get(name)


def core_names_for_mode(config: GuardConfig) -> list[str]:
    if config.policy.mode == "strict_readonly":
        names = ["read_file", "find_files", "grep_search", "context"]
        if config.agent.task_tools_enabled:
            names += ["task_begin", "task_report", "task_context"]
        if config.server.console_enabled:
            names += ["console_say"]
        return names
    if not config.agent.task_tools_enabled:
        return ["read_file", "write_file", "edit_file", "run_command", "find_files", "grep_search", "context", "manage_task"]
    names = [
        "read_file",
        "write_file",
        "edit_file",
        "run_command",
        "find_files",
        "grep_search",
        "context",
        "task_begin",
        "task_report",
        "task_context",
        "console_say",
        "manage_task",
    ]
    if not config.server.console_enabled:
        names.remove("console_say")
    return names


def instructions_for(specs: dict[str, ToolSpec], *, custom: str = "", server: str = "") -> str:
    names = set(specs)
    parts = ["You are operating a local Windows workspace through WinMCP Guard."]
    if {"task_begin", "task_report", "task_context"} <= names:
        parts.append("Use task_begin/task_report/task_context for long tasks. Prefer small, verifiable steps.")
    if "console_say" in names:
        parts.append("console_say is the live user console; answer pending replies before continuing.")
    if "run_command" in names:
        parts.append("run_command starts in the workspace. Long commands continue through manage_task.")
    if "manage_task" in names:
        parts.append("manage_task lists, inspects, and kills background commands; it is not the task board.")
    if "browser_open" in names:
        parts.append("Browser interaction requires confirmation in approval_all mode. Follow the browser URL schema for direct navigation.")
    if custom:
        parts.append(custom)
    if server:
        parts.append(server)
    return "\n\n".join(parts)
