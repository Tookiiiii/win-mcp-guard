from __future__ import annotations

from typing import Any

FORBIDDEN_SCHEMA_KEYS = {"$schema", "propertyNames", "additionalProperties", "$id", "$defs", "definitions"}


def sanitize_schema(node: Any) -> Any:
    if isinstance(node, list):
        return [sanitize_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in FORBIDDEN_SCHEMA_KEYS:
            continue
        if key == "const":
            result["enum"] = [value]
            continue
        if key in {"exclusiveMinimum", "exclusiveMaximum"}:
            target = "minimum" if key == "exclusiveMinimum" else "maximum"
            if isinstance(value, (int, float)) and -2_147_483_648 <= value <= 2_147_483_647:
                existing = result.get(target)
                if existing is None or (key == "exclusiveMinimum" and value > existing) or (key == "exclusiveMaximum" and value < existing):
                    result[target] = value
            continue
        if key in {"minimum", "maximum"} and isinstance(value, (int, float)) and not (-2_147_483_648 <= value <= 2_147_483_647):
            continue
        result[key] = sanitize_schema(value)
    if "type" in result and isinstance(result["type"], str):
        result["type"] = result["type"].lower()
    if "properties" in result and "type" not in result:
        result["type"] = "object"
    return result


def tool_schema(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    *,
    read_only: bool = False,
    destructive: bool = False,
    open_world: bool = False,
    idempotent: bool = False,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": required,
    }
    if not properties:
        schema.pop("properties")
    return {
        "name": name,
        "description": description,
        "inputSchema": sanitize_schema(schema),
        "annotations": {
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "openWorldHint": open_world,
            "idempotentHint": idempotent,
        },
    }


def core_schemas() -> dict[str, dict[str, Any]]:
    string = {"type": "string"}
    integer = {"type": "integer"}
    boolean = {"type": "boolean"}
    return {
        "read_file": tool_schema(
            "read_file",
            "Read a workspace text/Office/PDF file with paging and absolute byte offsets.",
            {
                "Path": string,
                "Paths": {"type": "array", "items": string},
                "StartLine": integer,
                "EndLine": integer,
                "ByteOffset": integer,
            },
            [],
            read_only=True,
        ),
        "write_file": tool_schema(
            "write_file",
            "Create, overwrite, or append a workspace file. Existing files require Overwrite or Append.",
            {"Path": string, "Content": string, "Overwrite": boolean, "Append": boolean},
            ["Path", "Content"],
            destructive=True,
        ),
        "edit_file": tool_schema(
            "edit_file",
            "Replace text in a workspace file. Target replaces all matches; Edits are atomic hunks.",
            {
                "Path": string,
                "Target": string,
                "Replacement": string,
                "Edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"Target": string, "Replacement": string},
                        "required": ["Target", "Replacement"],
                    },
                },
            },
            ["Path"],
            destructive=True,
        ),
        "run_command": tool_schema(
            "run_command",
            "Run a PowerShell 7 command in the workspace. Long commands continue through manage_task.",
            {
                "CommandLine": string,
                "Background": boolean,
                "WaitMsBeforeAsync": {"type": "integer", "minimum": 500, "maximum": 45000},
                "IsDaemon": boolean,
            },
            ["CommandLine"],
            destructive=True,
            open_world=True,
        ),
        "find_files": tool_schema(
            "find_files",
            "Find workspace files by name or glob, sorted and cursor-paged.",
            {"Path": string, "Pattern": string, "MaxResults": integer, "Cursor": integer},
            [],
            read_only=True,
        ),
        "grep_search": tool_schema(
            "grep_search",
            "Search workspace file contents with regex, glob, cursor, and timeout.",
            {
                "Path": string,
                "Pattern": string,
                "Glob": string,
                "CaseSensitive": boolean,
                "MaxResults": integer,
                "Cursor": integer,
            },
            ["Pattern"],
            read_only=True,
        ),
        "context": tool_schema(
            "context",
            "Return workspace, mode, AGENTS.md, active task steps, and recent files.",
            {},
            [],
            read_only=True,
        ),
        "task_begin": tool_schema(
            "task_begin",
            "Start or replace the active task board.",
            {"TaskId": string, "Title": string, "Goal": string, "Steps": {"type": "array", "items": string}, "Workspace": string, "Focus": string},
            ["Title", "Goal"],
        ),
        "task_report": tool_schema(
            "task_report",
            "Report progress, facts, dead ends, decisions, files, blockers, and next action.",
            {
                "TaskId": string,
                "StepIndex": integer,
                "Progress": string,
                "Focus": string,
                "Steps": {"type": "array", "items": string},
                "Facts": {"type": "array", "items": string},
                "DeadEnds": {"type": "array", "items": string},
                "Decisions": {"type": "array", "items": string},
                "Files": {"type": "array", "items": string},
                "Blockers": {"type": "array", "items": string},
                "Next": string,
            },
            ["TaskId"],
        ),
        "task_context": tool_schema(
            "task_context",
            "Resume, checkpoint, complete, or list task-board entries. To continue after reconnecting, resume with the original TaskId before reporting progress.",
            {"Action": {"type": "string", "enum": ["resume", "checkpoint", "complete", "list"]}, "TaskId": string, "Limit": integer},
            ["Action"],
        ),
        "console_say": tool_schema(
            "console_say",
            "Send a message to the local console and release pending reply gates.",
            {"Text": string, "ReplyTo": integer},
            ["Text"],
        ),
        "manage_task": tool_schema(
            "manage_task",
            "List, inspect, or kill background commands. This is not the task board.",
            {"Action": {"type": "string", "enum": ["list", "status", "kill"]}, "TaskId": string, "Cursor": integer, "MaxBytes": integer},
            ["Action"],
        ),
    }
