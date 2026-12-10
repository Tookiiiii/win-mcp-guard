from __future__ import annotations

from typing import Any

from .runtime import GuardRuntime
from .tool_types import ToolError, ToolOutput, as_int, ok


class TaskToolset:
    def __init__(self, runtime: GuardRuntime, workspace: str):
        self.runtime = runtime
        self.workspace = workspace

    def call(self, name: str, args: dict[str, Any], session_id: str) -> ToolOutput:
        if name == "console_say":
            return self._console_say(args, session_id)
        if name in {"task_begin", "task_report", "task_context"}:
            return self._task_tool(name, args, session_id)
        raise ToolError("UNKNOWN_TOOL", name)

    def _console_say(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        text = str(args.get("Text") or "").strip()
        if not text:
            raise ToolError("INVALID_ARGUMENT", "Text is required")
        reply_to = args.get("ReplyTo")
        try:
            reply_to_int = int(reply_to) if reply_to is not None else None
        except (TypeError, ValueError) as exc:
            raise ToolError("INVALID_ARGUMENT", "ReplyTo must be an integer") from exc
        message = self.runtime.add_ai_message(session_id, text, reply_to=reply_to_int)
        return ok({"message_id": message.message_id, "text": message.text})

    def _task_tool(self, name: str, args: dict[str, Any], session_id: str) -> ToolOutput:
        if name == "task_begin":
            title = str(args.get("Title") or "").strip()
            goal = str(args.get("Goal") or "").strip()
            if not title or not goal:
                raise ToolError("INVALID_ARGUMENT", "Title and Goal are required")
            task = self.runtime.tasks.begin(
                session_id,
                title=title,
                goal=goal,
                steps=args.get("Steps"),
                workspace=str(args.get("Workspace") or self.workspace),
                focus=str(args.get("Focus") or ""),
                task_id=str(args.get("TaskId") or "") or None,
            )
            self.runtime.event_bus.emit(kind="task", tool=name, outcome="info", risk="low", summary=f"Task: {task.title}", session=session_id)
            return ok({"task": task.to_dict()})
        if name == "task_report":
            task_id = str(args.get("TaskId") or "").strip()
            if not task_id:
                raise ToolError("INVALID_ARGUMENT", "TaskId is required")
            try:
                task = self.runtime.tasks.report(
                    session_id,
                    task_id=task_id,
                    step_index=args.get("StepIndex"),
                    progress=str(args.get("Progress") or ""),
                    focus=args.get("Focus"),
                    steps=args.get("Steps"),
                    facts=args.get("Facts"),
                    dead_ends=args.get("DeadEnds"),
                    decisions=args.get("Decisions"),
                    files=args.get("Files"),
                    blockers=args.get("Blockers"),
                    next_action=args.get("Next"),
                )
            except KeyError as exc:
                raise ToolError("TASK_NOT_FOUND", "task not found") from exc
            except ValueError as exc:
                raise ToolError("INVALID_ARGUMENT", str(exc)) from exc
            self.runtime.event_bus.emit(kind="task", tool=name, outcome="info", risk="low", summary=f"Task: {task.title}", session=session_id)
            return ok({"task": task.to_dict()})
        action = str(args.get("Action") or "").lower()
        if action not in {"resume", "checkpoint", "complete", "list"}:
            raise ToolError("INVALID_ARGUMENT", "Action must be resume/checkpoint/complete/list")
        try:
            result = self.runtime.tasks.context(session_id, action, args.get("TaskId"), as_int(args.get("Limit"), 20, minimum=1, maximum=100))
        except KeyError as exc:
            raise ToolError("TASK_NOT_FOUND", "task not found") from exc
        except ValueError as exc:
            raise ToolError("INVALID_ARGUMENT", str(exc)) from exc
        self.runtime.event_bus.emit(kind="task", tool=name, outcome="info", risk="low", summary=f"Task context: {action}", session=session_id)
        return ok(result)
