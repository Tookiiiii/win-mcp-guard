from __future__ import annotations

import asyncio
from typing import Any

from .command_tools import CommandToolset
from .config import GuardConfig
from .file_tools import FileToolset
from .packs import PackResult
from .policy import PolicyEngine
from .process_utils import PowerShellNotFound
from .runtime import GuardRuntime, RuntimeSession
from .task_tools import TaskToolset
from .tool_schemas import core_schemas, sanitize_schema
from .tool_specs import ToolSpec, core_names_for_mode, instructions_for, spec_for
from .tool_types import ToolError, ToolOutput, err

FILE_TOOLS = {"read_file", "write_file", "edit_file", "find_files", "grep_search", "context"}
COMMAND_TOOLS = {"run_command", "manage_task"}
TASK_TOOLS = {"task_begin", "task_report", "task_context", "console_say"}


def create_tool_packs(config: GuardConfig, runtime: GuardRuntime | None = None) -> tuple[Any, Any]:
    if config.policy.mode == "strict_readonly":
        return None, None
    windows_pack = None
    browser_pack = None
    if any((config.windows.everything, config.windows.gui, config.windows.python, config.windows.image)):
        from .windows_tools import WindowsToolset

        windows_pack = WindowsToolset(config, runtime=runtime)
    if config.browser.enabled:
        from .browser_tools import BrowserToolset

        browser_pack = BrowserToolset(config)
    return windows_pack, browser_pack


def build_tool_surface(
    config: GuardConfig,
    windows_toolset: Any = None,
    browser_toolset: Any = None,
) -> tuple[list[dict[str, Any]], dict[str, ToolSpec], dict[str, Any]]:
    base = core_schemas()
    names = core_names_for_mode(config)
    schemas = [base[name] for name in names if name in base]
    specs = {name: spec for name in names if (spec := spec_for(name)) is not None}
    packs: dict[str, Any] = {}
    for pack in (windows_toolset, browser_toolset):
        if pack is None or config.policy.mode == "strict_readonly":
            continue
        for raw_schema in pack.tool_schemas():
            schema = dict(raw_schema)
            if "inputSchema" not in schema and "input_schema" in schema:
                schema["inputSchema"] = schema.pop("input_schema")
            name = str(schema.get("name") or "")
            spec = spec_for(name)
            if spec is None:
                raise RuntimeError(f"pack tool is missing from the tool registry: {name}")
            schema.setdefault("annotations", {
                "readOnlyHint": spec.action == "read" and name not in {"gui_action", "run_python", "browser_open", "browser_act", "browser_close"},
                "destructiveHint": name in {"gui_action", "run_python", "browser_open", "browser_act", "browser_close"},
                "openWorldHint": name in {"run_command", "browser_open", "browser_act"},
                "idempotentHint": False,
            })
            schemas.append(schema)
            specs[name] = spec
            packs[name] = pack
    return schemas, specs, packs


class AgentToolset:
    def __init__(self, config: GuardConfig, runtime: GuardRuntime, *, windows_toolset: Any = None, browser_toolset: Any = None):
        self.config = config
        self.runtime = runtime
        self.policy: PolicyEngine = runtime.policy
        self.windows = windows_toolset
        self.browser = browser_toolset
        self.files = FileToolset(config, runtime)
        self.commands = CommandToolset(config, runtime)
        self.tasks = TaskToolset(runtime, str(config.workspace))
        self._schemas, self._specs, self._packs = build_tool_surface(config, windows_toolset, browser_toolset)
        self.runtime.tool_count = len(self._schemas)

    async def refresh(self) -> None:
        if self.config.policy.mode == "strict_readonly":
            old_browser = self.browser
            self.windows = None
            self.browser = None
            if old_browser is not None:
                await old_browser.close()
        elif self.windows is None and self.browser is None:
            self.windows, self.browser = create_tool_packs(self.config, self.runtime)
        self._schemas, self._specs, self._packs = build_tool_surface(self.config, self.windows, self.browser)
        self.runtime.tool_count = len(self._schemas)

    def spec_for(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def instructions(self) -> str:
        return instructions_for(
            self._specs,
            custom=self.runtime.tasks.custom_instructions(),
            server=self.config.server.instructions,
        )

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [sanitize_schema(schema) for schema in self._schemas]

    def has_tool(self, name: str) -> bool:
        return name in self._specs

    async def call(
        self, session: RuntimeSession, name: str, arguments: dict[str, Any] | None, *,
        approved: bool = False, command_deadline: float | None = None,
    ) -> ToolOutput:
        if session.closed:
            return err("DENIED", "MCP session was closed")
        session_id = session.session_id
        args = arguments or {}
        if not self.has_tool(name):
            return err("UNKNOWN_TOOL", f"unknown or disabled tool: {name}")
        try:
            pack = self._packs.get(name)
            if pack is not None:
                result: PackResult = await pack.call(name, args, session_id=session_id)
                return ToolOutput(result.data, result.images, result.is_error)
            if name in FILE_TOOLS:
                return await asyncio.to_thread(self.files.call, name, args, session_id, approved)
            if name in COMMAND_TOOLS:
                return await asyncio.to_thread(self.commands.call, name, args, session, command_deadline=command_deadline)
            if name in TASK_TOOLS:
                return self.tasks.call(name, args, session_id)
            return err("UNKNOWN_TOOL", f"unknown tool: {name}")
        except ToolError as exc:
            return err(exc.code, exc.message, **exc.data)
        except (PowerShellNotFound, FileNotFoundError) as exc:
            return err("NOT_FOUND", str(exc))
        except PermissionError as exc:
            return err("DENIED", str(exc))
        except Exception as exc:
            return err("TOOL_ERROR", f"{type(exc).__name__}: {exc}")
