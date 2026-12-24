from __future__ import annotations

from typing import Any

from .config import NativeToolsConfig


def build_builtin_tool_schemas(
    tcfg: NativeToolsConfig,
    native_schemas: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build the full ordered MCP tool schema list for standalone WinMCP Guard."""
    schemas: list[dict[str, Any]] = [
        {
            "name": "file_read",
            "description": "Read 1 file (`path`) or up to 20 (`paths`). Supports `symbol`, `start_line`/`end_line`, `char_offset`/`max_chars`, `spill:`/`job:` handles.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "paths": {"type": "array", "items": {"type": "string"}, "description": "Batch file paths (up to 20)."},
                    "symbol": {"type": "string", "description": "Read exact symbol range from file_outline (e.g. 'Class.method')."},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "char_offset": {"type": "integer"},
                    "max_chars": {"type": "integer"},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "file_outline",
            "description": "List classes, functions, headings & line ranges of a file before reading.",
            "inputSchema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "file_write",
            "description": "Atomically write a file. Prefer `run_python` for >200-line doc transforms.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "overwrite": {"type": "boolean", "default": True},
                    "encoding": {"type": "string", "enum": ["utf-8", "base64"], "default": "utf-8"},
                    "explanation": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "file_edit",
            "description": "CRLF-safe search-and-replace with tolerant indent fallback and optional expected_sha256 concurrency check.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "edits": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "old_text": {"type": "string"},
                                "new_text": {"type": "string"},
                                "replace_all": {"type": "boolean", "default": False},
                            },
                            "required": ["old_text", "new_text"],
                        },
                    },
                    "expected_sha256": {"type": "string"},
                    "return_diff": {"type": "boolean", "default": False},
                    "explanation": {"type": "string"},
                },
                "required": ["path", "edits"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "file_patch",
            "description": "Atomically apply unified diff patch relative to cwd.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "patch": {"type": "string"},
                    "cwd": {"type": "string", "default": "."},
                    "return_diff": {"type": "boolean", "default": False},
                    "explanation": {"type": "string"},
                },
                "required": ["patch"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "file_delete",
            "description": "Delete a file or directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "recursive": {"type": "boolean", "default": False},
                    "explanation": {"type": "string"},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
        {
            "name": "file_list",
            "description": "List directory entries (forbidden zones excluded).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                    "recursive": {"type": "boolean", "default": False},
                    "max_entries": {"type": "integer", "default": 200},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "file_tree",
            "description": "Render directory tree.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "cwd": {"type": "string", "default": "."},
                    "depth": {"type": "integer", "default": 3},
                    "max_entries": {"type": "integer", "default": 300},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "file_grep",
            "description": "Search text/regex via streaming ripgrep (supports files_only, context, spill:/job: handles).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "cwd": {"type": "string", "default": "."},
                    "glob": {"type": "string"},
                    "regex": {"type": "boolean", "default": True},
                    "case_sensitive": {"type": "boolean", "default": False},
                    "max_results": {"type": "integer", "default": 100},
                    "context": {"type": "integer", "default": 0},
                    "files_only": {"type": "boolean", "default": False},
                    "flat": {"type": "boolean", "default": False},
                },
                "required": ["query"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "image_view",
            "description": "View a local image (auto-compressed unless original=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "original": {"type": "boolean", "default": False},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "git_checkpoint",
            "description": "Create non-destructive Git snapshot (`git stash create`).",
            "inputSchema": {
                "type": "object",
                "properties": {"cwd": {"type": "string", "default": "."}, "label": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "run_shell",
            "description": "Run a shell command (`command`) or batch (`commands`, max 20). Pass `session` to persist cwd/env/venv across calls.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "commands": {"type": "array", "items": {"type": "string"}},
                    "stop_on_error": {"type": "boolean", "default": True},
                    "cwd": {
                        "type": "string",
                        "description": "Working directory. Omit when reusing an existing `session` to preserve its current directory.",
                    },
                    "timeout_s": {"type": "integer", "default": 30},
                    "session": {"type": "string"},
                    "reset": {"type": "boolean", "default": False},
                    "explanation": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "run_python",
            "description": "Run UTF-8 Python via host Python. Pass `session` to keep imports/vars warm across calls.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "cwd": {"type": "string", "default": "."},
                    "timeout_s": {"type": "integer", "default": 60},
                    "python_bin": {"type": "string"},
                    "session": {"type": "string"},
                    "reset": {"type": "boolean", "default": False},
                    "explanation": {"type": "string"},
                },
                "required": ["code"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "job_start",
            "description": "Start background PowerShell job (streams logs to disk; returns job_id & handle).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "cwd": {"type": "string", "default": "."},
                    "name": {"type": "string"},
                    "explanation": {"type": "string"},
                },
                "required": ["command"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "job_list",
            "description": "List running and recent completed background jobs.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "job_tail",
            "description": "Tail or filter (`grep`/`since_line`) background job logs.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "job_id": {"type": "string"},
                    "lines": {"type": "integer", "default": 120},
                    "grep": {"type": "string"},
                    "since_line": {"type": "integer"},
                },
                "required": ["job_id"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "job_stop",
            "description": "Stop a running background job.",
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "string"}},
                "required": ["job_id"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
        {
            "name": "job_cleanup",
            "description": "Remove completed job(s) and delete their log files.",
            "inputSchema": {
                "type": "object",
                "properties": {"job_id": {"type": "string"}},
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True},
        },
    ]

    schemas.extend(native_schemas)

    schemas.extend([
        {
            "name": "gui_list",
            "description": "List visible desktop windows.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "gui_state",
            "description": "Inspect deep UIA controls (no screenshot by default; pass screenshot=true if needed).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "hwnd": {"type": "integer"},
                    "title_contains": {"type": "string"},
                    "screenshot": {"type": "boolean", "default": tcfg.gui_state_default_screenshot},
                    "image_format": {"type": "string", "enum": ["jpeg", "png", "webp"]},
                    "max_elements": {"type": "integer", "default": 120},
                    "max_depth": {"type": "integer", "default": tcfg.gui_state_max_depth},
                    "include_containers": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "gui_action",
            "description": "Run 1 desktop action or ordered macro (`steps`, max 20, incl. `wait`), with IME-safe paste and `return_state`.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "click", "double_click", "right_click",
                            "click_control", "type_text", "paste_text",
                            "set_value", "hotkey", "scroll", "focus", "wait",
                        ],
                    },
                    "steps": {"type": "array", "items": {"type": "object"}},
                    "stop_on_error": {"type": "boolean", "default": True},
                    "return_state": {"type": "boolean", "default": False},
                    "settle_ms": {"type": "integer", "default": 250},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "text": {"type": "string"},
                    "paste": {"type": "boolean"},
                    "keys": {"type": "string"},
                    "delta": {"type": "integer", "default": -3},
                    "ms": {"type": "integer", "default": 250},
                    "hwnd": {"type": "integer"},
                    "title_contains": {"type": "string"},
                    "control_name": {"type": "string"},
                    "control_type": {"type": "string"},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "browser_open",
            "description": "Open http/https URL in Playwright Chromium (optional isolated persistent profile).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "session_id": {"type": "string", "default": "default"},
                    "profile": {"type": "string"},
                    "headless": {"type": "boolean", "default": True},
                    "wait_until": {"type": "string", "default": "domcontentloaded"},
                },
                "required": ["url"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "browser_snapshot",
            "description": "Capture paginated page text, interactive selectors, and optional screenshot.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "default": "default"},
                    "include_text": {"type": "boolean", "default": True},
                    "text_offset": {"type": "integer", "default": 0},
                    "max_text_chars": {"type": "integer", "default": tcfg.browser_text_max_chars},
                    "include_elements": {"type": "boolean", "default": True},
                    "screenshot": {
                        "type": "boolean",
                        "default": tcfg.browser_snapshot_default_screenshot,
                    },
                    "full_page": {"type": "boolean", "default": False},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        },
        {
            "name": "browser_act",
            "description": "Interact with open browser session (click, fill, press, goto, wait, scroll).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "default": "default"},
                    "action": {
                        "type": "string",
                        "enum": ["click", "fill", "press", "goto", "wait", "scroll"],
                    },
                    "selector": {"type": "string"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "url": {"type": "string"},
                    "ms": {"type": "integer", "default": 1000},
                    "delta_y": {"type": "integer", "default": 500},
                },
                "required": ["action"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
        {
            "name": "browser_close",
            "description": "Close a browser session (or '*' for all).",
            "inputSchema": {
                "type": "object",
                "properties": {"session_id": {"type": "string", "default": "default"}},
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False},
        },
    ])

    return schemas
