from __future__ import annotations

from typing import Any

from .config import GuardConfig
from .process_utils import BackgroundLimit, JobManager, ProcessRecord, resolve_powershell
from .runtime import GuardRuntime, RuntimeSession
from .tool_types import ToolError, ToolOutput, as_int, err, ok

MAX_SPILL_INLINE = 32_000


class CommandToolset:
    def __init__(self, config: GuardConfig, runtime: GuardRuntime):
        self.config = config
        self.runtime = runtime
        self.jobs: JobManager = runtime.jobs
        self.workspace = config.workspace

    def call(
        self, name: str, args: dict[str, Any], session: RuntimeSession, *, command_deadline: float | None = None,
    ) -> ToolOutput:
        if name == "run_command":
            return self._run_command(args, session, command_deadline)
        if name == "manage_task":
            return self._manage_task(args, session.session_id)
        raise ToolError("UNKNOWN_TOOL", name)

    def _run_command(self, args: dict[str, Any], session: RuntimeSession, command_deadline: float | None) -> ToolOutput:
        session_id = session.session_id
        command = args.get("CommandLine")
        if not isinstance(command, str) or not command.strip():
            raise ToolError("INVALID_ARGUMENT", "CommandLine is required")
        background = bool(args.get("Background", False) or args.get("IsDaemon", False))
        clock = self.runtime.clock
        wait_ms = as_int(args.get("WaitMsBeforeAsync"), 45000, minimum=500, maximum=45000)
        deadline = clock.monotonic() + min(wait_ms / 1000, self.config.agent.command_timeout_s)
        if command_deadline is not None:
            deadline = min(deadline, command_deadline)
        executable, shell_name = resolve_powershell(self.config.agent.allow_windows_powershell_5_1)
        if not background and not self.jobs.begin_foreground(session_id):
            raise ToolError("TASK_LIMIT", "foreground command limit reached")
        record = None
        try:
            try:
                record = self.jobs.start(
                    session_id=session_id, session_closed=lambda: session.closed, command=command, cwd=self.workspace,
                    shell=shell_name, executable=executable, background=background,
                )
            except BackgroundLimit as exc:
                raise ToolError("TASK_LIMIT", str(exc)) from exc
            result: dict[str, Any] = {"task_id": record.task_id, "shell": shell_name}
            if shell_name == "windows_powershell_5_1":
                result["warning"] = "Windows PowerShell 5.1 fallback was used; install PowerShell 7."
                self.runtime.event_bus.emit(kind="system", tool="run_command", outcome="info", risk="medium", summary="PowerShell 5.1 fallback", session=session_id)
            if background:
                self.runtime.event_bus.emit(kind="background_task", tool="run_command", outcome="info", risk="low", summary=f"Started {record.task_id}", session=session_id)
                return ok({**result, "status": record.status})
            if not record.done.wait(max(0, deadline - clock.monotonic())):
                if self.jobs.promote(record):
                    self.runtime.event_bus.emit(kind="background_task", tool="run_command", outcome="info", risk="low", summary=f"Promoted {record.task_id}", session=session_id)
                    return ok({**result, "status": record.status, "promoted": True})
                if not record.done.is_set():
                    try:
                        self.jobs.terminate(record)
                    except RuntimeError as exc:
                        return err("TASK_STOP_FAILED", str(exc), **result)
                    if record.status == "killed":
                        return err("TASK_LIMIT", "background task limit reached; foreground command was terminated", **result)
            readers_done = record.readers_done.wait(min(2.0, max(0, deadline - clock.monotonic())))
            stdout, stderr, out_path, err_path = self._command_output(record)
            result.update(ok=True, status=record.status, exit_code=record.exit_code, stdout=stdout, stderr=stderr)
            if not readers_done:
                result["output_truncated"] = True
            if out_path:
                result["stdout_path"] = out_path
            if err_path:
                result["stderr_path"] = err_path
            return ToolOutput(result)
        finally:
            if not background:
                self.jobs.end_foreground(session_id)
                if record is not None:
                    self.jobs.cleanup_foreground(record)

    def _command_output(self, record: ProcessRecord) -> tuple[str, str, str | None, str | None]:
        stdout, _stdout_dropped = record.stdout.snapshot()
        stderr, _stderr_dropped = record.stderr.snapshot()
        out_path = None
        err_path = None
        if len(stdout.encode("utf-8")) > MAX_SPILL_INLINE:
            out_path = str(self.runtime.spill.write_text("stdout", stdout, ".log"))
            stdout = stdout[:MAX_SPILL_INLINE] + "\n... [stdout spilled] ..."
        if len(stderr.encode("utf-8")) > MAX_SPILL_INLINE:
            err_path = str(self.runtime.spill.write_text("stderr", stderr, ".log"))
            stderr = stderr[:MAX_SPILL_INLINE] + "\n... [stderr spilled] ..."
        return stdout, stderr, out_path, err_path

    def _manage_task(self, args: dict[str, Any], session_id: str) -> ToolOutput:
        action = str(args.get("Action") or "").lower()
        if action not in {"list", "status", "kill"}:
            raise ToolError("INVALID_ARGUMENT", "Action must be list/status/kill")
        if action == "list":
            return ok({"tasks": self.jobs.list(session_id)})
        task_id = str(args.get("TaskId") or "").strip()
        if not task_id:
            raise ToolError("INVALID_ARGUMENT", "TaskId is required")
        try:
            if action == "kill":
                result = self.jobs.kill(session_id, task_id)
                self.runtime.event_bus.emit(kind="background_task", tool="manage_task", outcome="info", risk="low", summary=f"Stopped {task_id}", session=session_id)
                return ok({"task": result})
            cursor = as_int(args.get("Cursor"), 0, minimum=0)
            max_bytes = as_int(args.get("MaxBytes"), 65536, minimum=1, maximum=4_000_000)
            return ok(self.jobs.read(session_id, task_id, cursor=cursor, max_bytes=max_bytes))
        except KeyError as exc:
            raise ToolError("TASK_NOT_FOUND", "task not found") from exc
