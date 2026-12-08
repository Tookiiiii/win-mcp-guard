from __future__ import annotations

import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

StepStatus = Literal["pending", "in_progress", "done", "blocked", "skipped"]
TaskStatus = Literal["active", "paused", "completed", "archived"]
EntryKind = Literal["plan", "progress", "checkpoint", "blocker", "complete", "user_note", "system"]

_VALID_STEP_STATUSES = frozenset({"pending", "in_progress", "done", "blocked", "skipped"})
_VALID_ENTRY_KINDS = frozenset({"plan", "progress", "checkpoint", "blocker", "complete", "user_note", "system"})
_MAX_TASKS = 40
_MAX_ENTRIES_PER_TASK = 120
_MAX_SPILLOVER_FILES = 40


@dataclass
class TaskStep:
    title: str
    status: StepStatus = "pending"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"title": self.title, "status": self.status, "note": self.note}

    @classmethod
    def from_raw(cls, raw: Any) -> TaskStep | None:
        if isinstance(raw, str):
            title = raw.strip()
            return cls(title=title) if title else None
        if isinstance(raw, dict):
            title = str(raw.get("title") or raw.get("name") or "").strip()
            if not title:
                return None
            st = str(raw.get("status") or "pending").strip().lower()
            if st not in _VALID_STEP_STATUSES:
                st = "pending"
            note = str(raw.get("note") or "").strip()
            return cls(title=title, status=st, note=note)  # type: ignore[arg-type]
        return None


@dataclass
class TaskProgressEntry:
    entry_id: str
    timestamp: float
    kind: EntryKind
    phase: str
    message: str
    delivered: bool = True
    delivered_via_tool: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "timestamp": self.timestamp,
            "kind": self.kind,
            "phase": self.phase,
            "message": self.message,
            "delivered": self.delivered,
            "delivered_via_tool": self.delivered_via_tool,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskProgressEntry:
        kind = str(data.get("kind") or "progress")
        if kind not in _VALID_ENTRY_KINDS:
            kind = "progress"
        return cls(
            entry_id=str(data.get("entry_id") or secrets.token_hex(4)),
            timestamp=float(data.get("timestamp") or time.time()),
            kind=kind,  # type: ignore[arg-type]
            phase=str(data.get("phase") or ""),
            message=str(data.get("message") or ""),
            delivered=bool(data.get("delivered", True)),
            delivered_via_tool=str(data.get("delivered_via_tool") or ""),
        )


@dataclass
class SteeringNote:
    note_id: str
    timestamp: float
    text: str
    task_id: str | None = None
    delivered: bool = False
    delivered_at: float | None = None
    delivered_via_tool: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SteeringNote:
        return cls(
            note_id=str(data.get("note_id") or secrets.token_hex(4)),
            timestamp=float(data.get("timestamp") or time.time()),
            text=str(data.get("text") or ""),
            task_id=data.get("task_id") if isinstance(data.get("task_id"), str) else None,
            delivered=bool(data.get("delivered", False)),
            delivered_at=float(data["delivered_at"]) if data.get("delivered_at") is not None else None,
            delivered_via_tool=str(data.get("delivered_via_tool") or ""),
        )


@dataclass
class TaskRecord:
    task_id: str
    title: str
    goal: str
    workspace: str = ""
    status: TaskStatus = "active"
    focus: str = ""
    steps: list[TaskStep] = field(default_factory=list)
    key_facts: list[str] = field(default_factory=list)
    ruled_out: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    touched_files: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    next_action: str = ""
    entries: list[TaskProgressEntry] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None
    tool_calls_count: int = 0

    def progress_summary(self) -> dict[str, int]:
        total = len(self.steps)
        done = sum(1 for s in self.steps if s.status == "done")
        in_progress = sum(1 for s in self.steps if s.status == "in_progress")
        blocked = sum(1 for s in self.steps if s.status == "blocked")
        return {
            "total": total,
            "done": done,
            "in_progress": in_progress,
            "blocked": blocked,
            "percent": int(round((done / total) * 100)) if total else (100 if self.status == "completed" else 0),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "goal": self.goal,
            "workspace": self.workspace,
            "status": self.status,
            "focus": self.focus,
            "steps": [s.to_dict() for s in self.steps],
            "progress": self.progress_summary(),
            "key_facts": list(self.key_facts),
            "ruled_out": list(self.ruled_out),
            "decisions": list(self.decisions),
            "touched_files": list(self.touched_files),
            "blockers": list(self.blockers),
            "next_action": self.next_action,
            "entries": [e.to_dict() for e in self.entries],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "tool_calls_count": self.tool_calls_count,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaskRecord:
        steps: list[TaskStep] = []
        for raw_step in data.get("steps") or []:
            st = TaskStep.from_raw(raw_step)
            if st is not None:
                steps.append(st)
        entries = [
            TaskProgressEntry.from_dict(item)
            for item in (data.get("entries") or [])
            if isinstance(item, dict)
        ]
        status = str(data.get("status") or "active")
        if status not in {"active", "paused", "completed", "archived"}:
            status = "active"
        return cls(
            task_id=str(data.get("task_id") or f"t-{secrets.token_hex(3)}"),
            title=str(data.get("title") or "Untitled Task"),
            goal=str(data.get("goal") or ""),
            workspace=str(data.get("workspace") or ""),
            status=status,  # type: ignore[arg-type]
            focus=str(data.get("focus") or ""),
            steps=steps,
            key_facts=[str(x) for x in (data.get("key_facts") or []) if str(x).strip()],
            ruled_out=[str(x) for x in (data.get("ruled_out") or []) if str(x).strip()],
            decisions=[str(x) for x in (data.get("decisions") or []) if str(x).strip()],
            touched_files=[str(x) for x in (data.get("touched_files") or []) if str(x).strip()],
            blockers=[str(x) for x in (data.get("blockers") or []) if str(x).strip()],
            next_action=str(data.get("next_action") or ""),
            entries=entries[-_MAX_ENTRIES_PER_TASK:],
            created_at=float(data.get("created_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            completed_at=float(data["completed_at"]) if data.get("completed_at") is not None else None,
            tool_calls_count=int(data.get("tool_calls_count") or 0),
        )


def _merge_unique(target: list[str], additions: list[str] | str | None, max_items: int) -> None:
    if not additions:
        return
    items = [additions] if isinstance(additions, str) else list(additions)
    existing = set(target)
    for raw in items:
        text = str(raw).strip()
        if not text or text in existing:
            continue
        target.append(text)
        existing.add(text)
    if len(target) > max_items:
        del target[:-max_items]


def build_mcp_server_instructions() -> str:
    """Protocol-level instructions injected in MCP `initialize` for continuous multi-step work."""
    return (
        "WinMCP Guard Continuous Task & Live Reporting Protocol:\n"
        "1. For any multi-step task (3+ tool calls), call `task_begin` first to register a concise goal and ordered steps.\n"
        "2. Work in logical waves and call `task_report` after each wave (or whenever hitting a blocker/pivot) with a brief "
        "human-readable Chinese progress update, updated step statuses, verified facts, ruled-out paths, and next action. "
        "This streams live progress to the user's local desktop console even while the web UI is still thinking.\n"
        "3. Before context grows long, before pausing, or when finishing a milestone, call `task_context(action='checkpoint')` "
        "or `task_context(action='complete')`. When starting a fresh chat to continue prior work, call `task_context(action='resume')` "
        "first to restore compact working memory.\n"
        "4. If any tool result includes `_console_user_notes`, treat them as real-time steering instructions sent by the user "
        "from the desktop console and adapt immediately.\n"
        "5. If a large tool output is spilled to `state/spillover/...`, read only the needed line ranges with `file_read` "
        "or search it with `file_grep` instead of re-dumping full logs."
    )


def build_gemini_user_prompt_snippet() -> str:
    """Copy-pasteable prompt for Gemini Web Saved Info / Gem / opening message."""
    return (
        "你通过 WinMCP Guard 连接我的本地 Windows 电脑执行任务。请严格遵守以下连续工作与汇报协作习惯：\n"
        "1. 多步骤或长任务开始前，先调用 `task_begin` 建立清晰的目标与步骤清单；如果是接续之前未完成的工作，先调用 `task_context(action=\"resume\")` 读取现场交接包。\n"
        "2. 禁止闷头连续跑十几步不汇报：每完成一轮信息收集、代码修改或测试验证，或一旦遇到报错/卡点/换向，立刻调用 `task_report` 更新当前焦点（focus）、步骤进度（steps）和 1~3 句中文进度汇报（含已验证事实、刚排除的弯路、下一步动作），实时同步到我的本地控制台。\n"
        "3. 长输出如果被自动落盘到 `state/spillover/...`，请用 `file_grep` 或带 `start_line`/`end_line` 的 `file_read` 按需精准查看，保持上下文轻盈。\n"
        "4. 如果任何工具返回里附带 `_console_user_notes`，那是我在本地控制台发给你的实时插话纠偏指令，请立刻优先响应并调整后续动作。\n"
        "5. 阶段收尾或上下文接近上限时，调用 `task_context(action=\"checkpoint\")` 保存交接快照；全部完成后调用 `task_context(action=\"complete\")`。"
    )


class TaskContinuityStore:
    """Persistent task board, live progress stream, handoff snapshot builder, and steering queue."""

    def __init__(self, state_dir: Path):
        self._state_dir = state_dir
        self._tasks_dir = state_dir / "tasks"
        self._spillover_dir = state_dir / "spillover"
        self._tasks_dir.mkdir(parents=True, exist_ok=True)
        self._spillover_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self._tasks_dir / "tasks_state.json"
        self._handoff_file = self._tasks_dir / "active_handoff.md"

        self._lock = threading.RLock()
        self._tasks: dict[str, TaskRecord] = {}
        self._active_task_id: str | None = None
        self._steering_notes: list[SteeringNote] = []
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

        self._load()

    @property
    def spillover_dir(self) -> Path:
        return self._spillover_dir

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def unsubscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            if callback in self._listeners:
                self._listeners.remove(callback)

    def _emit_change(self, event_type: str, payload: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        msg = {"type": event_type, "timestamp": time.time(), **payload}
        for cb in listeners:
            try:
                cb(msg)
            except Exception:
                pass

    def _load(self) -> None:
        if not self._state_file.exists():
            return
        try:
            raw = json.loads(self._state_file.read_text(encoding="utf-8"))
        except Exception:
            return
        with self._lock:
            self._tasks.clear()
            for item in raw.get("tasks") or []:
                if isinstance(item, dict):
                    rec = TaskRecord.from_dict(item)
                    self._tasks[rec.task_id] = rec
            active_id = raw.get("active_task_id")
            self._active_task_id = active_id if isinstance(active_id, str) and active_id in self._tasks else None
            self._steering_notes = [
                SteeringNote.from_dict(n)
                for n in (raw.get("steering_notes") or [])
                if isinstance(n, dict)
            ][-100:]

    def _save_locked(self) -> None:
        # Keep bounded task history (most recently updated first)
        if len(self._tasks) > _MAX_TASKS:
            ordered = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
            keep_ids = {t.task_id for t in ordered[:_MAX_TASKS]}
            if self._active_task_id:
                keep_ids.add(self._active_task_id)
            for tid in list(self._tasks.keys()):
                if tid not in keep_ids:
                    self._tasks.pop(tid, None)

        ordered_tasks = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
        payload = {
            "active_task_id": self._active_task_id,
            "tasks": [t.to_dict() for t in ordered_tasks],
            "steering_notes": [n.to_dict() for n in self._steering_notes[-100:]],
        }
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._state_file)

        # Also maintain a readable Markdown handoff sheet for the active task
        active = self._tasks.get(self._active_task_id) if self._active_task_id else None
        if active is not None:
            try:
                self._handoff_file.write_text(self._render_handoff_markdown_locked(active), encoding="utf-8")
            except OSError:
                pass

    def _render_handoff_markdown_locked(self, task: TaskRecord) -> str:
        prog = task.progress_summary()
        lines = [
            f"# 任务交接快照：{task.title}",
            f"- **Task ID**: `{task.task_id}`",
            f"- **状态**: `{task.status}` ({prog['done']}/{prog['total']} 步完成)",
        ]
        if task.workspace:
            lines.append(f"- **工作目录**: `{task.workspace}`")
        if task.goal:
            lines.append(f"- **总目标**: {task.goal}")
        if task.focus:
            lines.append(f"- **当前焦点**: {task.focus}")

        if task.steps:
            lines.append("\n## 步骤进度")
            icons = {"done": "[x]", "in_progress": "[~]", "blocked": "[!]", "skipped": "[-]", "pending": "[ ]"}
            for i, s in enumerate(task.steps, 1):
                note_part = f" — {s.note}" if s.note else ""
                lines.append(f"{i}. {icons.get(s.status, '[ ]')} {s.title}{note_part}")

        if task.key_facts:
            lines.append("\n## 已验证的关键事实")
            for f in task.key_facts[-12:]:
                lines.append(f"- {f}")

        if task.ruled_out:
            lines.append("\n## 已排除的假设/弯路")
            for r in task.ruled_out[-8:]:
                lines.append(f"- {r}")

        if task.decisions:
            lines.append("\n## 已确认决策")
            for d in task.decisions[-8:]:
                lines.append(f"- {d}")

        if task.touched_files:
            lines.append("\n## 已涉及/修改文件")
            for p in task.touched_files[-16:]:
                lines.append(f"- `{p}`")

        if task.blockers:
            lines.append("\n## 当前卡点")
            for b in task.blockers[-6:]:
                lines.append(f"- {b}")

        if task.next_action:
            lines.append(f"\n## 建议下一步\n{task.next_action}")

        recent_progress = [e for e in task.entries if e.kind in {"progress", "checkpoint", "blocker", "user_note"}][-5:]
        if recent_progress:
            lines.append("\n## 最近进展摘录")
            for e in recent_progress:
                ts = time.strftime("%H:%M:%S", time.localtime(e.timestamp))
                prefix = "用户插话" if e.kind == "user_note" else (e.phase or e.kind)
                lines.append(f"- [{ts}] **{prefix}**: {e.message}")

        lines.append(
            f"\n> 请先调用 `task_context(action=\"resume\", task_id=\"{task.task_id}\")` 接续以上工作，并继续按阶段调用 `task_report` 实时汇报进度。"
        )
        return "\n".join(lines).strip() + "\n"

    def begin_task(
        self,
        *,
        title: str,
        goal: str = "",
        steps: list[Any] | None = None,
        workspace: str = "",
        focus: str = "",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        clean_title = title.strip() or "未命名长任务"
        clean_goal = goal.strip() or clean_title
        parsed_steps: list[TaskStep] = []
        for raw in steps or []:
            st = TaskStep.from_raw(raw)
            if st is not None:
                parsed_steps.append(st)
        if parsed_steps and not any(s.status == "in_progress" for s in parsed_steps):
            if parsed_steps[0].status == "pending":
                parsed_steps[0].status = "in_progress"

        now = time.time()
        with self._lock:
            # Pause previous active task if starting a distinct new one
            if self._active_task_id and self._active_task_id != task_id:
                prev = self._tasks.get(self._active_task_id)
                if prev is not None and prev.status == "active":
                    prev.status = "paused"
                    prev.updated_at = now

            if task_id and task_id in self._tasks:
                rec = self._tasks[task_id]
                rec.title = clean_title
                rec.goal = clean_goal
                if workspace.strip():
                    rec.workspace = workspace.strip()
                if parsed_steps:
                    rec.steps = parsed_steps
                rec.status = "active"
                rec.focus = focus.strip() or rec.focus or (parsed_steps[0].title if parsed_steps else clean_title)
                rec.updated_at = now
                rec.completed_at = None
            else:
                tid = task_id.strip() if task_id and task_id.strip() else (
                    f"t-{time.strftime('%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(2)}"
                )
                rec = TaskRecord(
                    task_id=tid,
                    title=clean_title,
                    goal=clean_goal,
                    workspace=workspace.strip(),
                    status="active",
                    focus=focus.strip() or (parsed_steps[0].title if parsed_steps else clean_title),
                    steps=parsed_steps,
                    created_at=now,
                    updated_at=now,
                )
                self._tasks[tid] = rec

            rec.entries.append(
                TaskProgressEntry(
                    entry_id=secrets.token_hex(4),
                    timestamp=now,
                    kind="plan",
                    phase=rec.focus,
                    message=f"已建立任务计划：{rec.goal}" + (f"（共 {len(rec.steps)} 步）" if rec.steps else ""),
                )
            )
            self._active_task_id = rec.task_id
            self._save_locked()
            snapshot = rec.to_dict()

        self._emit_change("task_updated", {"task": snapshot, "active_task_id": snapshot["task_id"]})
        return snapshot

    def report_progress(
        self,
        *,
        report: str = "",
        focus: str = "",
        steps: list[Any] | None = None,
        step_index: int | None = None,
        step_status: str | None = None,
        step_note: str | None = None,
        facts: list[str] | str | None = None,
        ruled_out: list[str] | str | None = None,
        decisions: list[str] | str | None = None,
        touched_files: list[str] | str | None = None,
        blockers: list[str] | str | None = None,
        clear_blockers: bool = False,
        next_action: str | None = None,
        kind: str = "progress",
        task_id: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        entry_kind: EntryKind = kind if kind in _VALID_ENTRY_KINDS else "progress"  # type: ignore[assignment]

        with self._lock:
            target_id = task_id or self._active_task_id
            rec = self._tasks.get(target_id) if target_id else None
            if rec is None:
                # Auto-create an active task so reporting never fails mid-flight
                auto_title = focus.strip() or (report.strip()[:48] if report.strip() else "进行中的连续任务")
                tid = f"t-{time.strftime('%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(2)}"
                rec = TaskRecord(
                    task_id=tid,
                    title=auto_title,
                    goal=report.strip() or auto_title,
                    status="active",
                    focus=focus.strip() or auto_title,
                    created_at=now,
                    updated_at=now,
                )
                self._tasks[tid] = rec
                self._active_task_id = tid

            if rec.status == "paused":
                rec.status = "active"
                self._active_task_id = rec.task_id

            if focus.strip():
                rec.focus = focus.strip()

            if steps is not None:
                parsed: list[TaskStep] = []
                for raw in steps:
                    st = TaskStep.from_raw(raw)
                    if st is not None:
                        parsed.append(st)
                if parsed:
                    rec.steps = parsed
            elif step_index is not None and 1 <= step_index <= len(rec.steps):
                target_step = rec.steps[step_index - 1]
                if step_status and step_status.strip().lower() in _VALID_STEP_STATUSES:
                    target_step.status = step_status.strip().lower()  # type: ignore[assignment]
                if step_note is not None:
                    target_step.note = step_note.strip()

            _merge_unique(rec.key_facts, facts, max_items=24)
            _merge_unique(rec.ruled_out, ruled_out, max_items=16)
            _merge_unique(rec.decisions, decisions, max_items=16)
            _merge_unique(rec.touched_files, touched_files, max_items=40)

            if clear_blockers:
                rec.blockers.clear()
            if blockers:
                _merge_unique(rec.blockers, blockers, max_items=10)
                if entry_kind == "progress":
                    entry_kind = "blocker"

            if next_action is not None:
                rec.next_action = next_action.strip()

            msg = report.strip()
            if not msg and focus.strip():
                msg = f"切换焦点：{focus.strip()}"
            if msg:
                rec.entries.append(
                    TaskProgressEntry(
                        entry_id=secrets.token_hex(4),
                        timestamp=now,
                        kind=entry_kind,
                        phase=rec.focus,
                        message=msg,
                    )
                )
                if len(rec.entries) > _MAX_ENTRIES_PER_TASK:
                    rec.entries = rec.entries[-_MAX_ENTRIES_PER_TASK:]

            rec.updated_at = now
            self._save_locked()
            snapshot = rec.to_dict()

        self._emit_change("task_updated", {"task": snapshot, "active_task_id": self._active_task_id})
        return snapshot

    def checkpoint_task(self, *, task_id: str | None = None, summary: str = "", next_action: str | None = None) -> dict[str, Any]:
        with self._lock:
            target_id = task_id or self._active_task_id
            rec = self._tasks.get(target_id) if target_id else None
            if rec is None:
                return {"ok": False, "error": "No active task found. Call task_begin first."}
            now = time.time()
            if next_action is not None:
                rec.next_action = next_action.strip()
            msg = summary.strip() or f"已保存阶段交接快照（当前进度 {rec.progress_summary()['done']}/{rec.progress_summary()['total']}）"
            rec.entries.append(
                TaskProgressEntry(
                    entry_id=secrets.token_hex(4),
                    timestamp=now,
                    kind="checkpoint",
                    phase=rec.focus or "阶段快照",
                    message=msg,
                )
            )
            rec.updated_at = now
            self._save_locked()
            handoff_md = self._render_handoff_markdown_locked(rec)
            snapshot = rec.to_dict()

        self._emit_change("task_updated", {"task": snapshot, "active_task_id": self._active_task_id})
        return {
            "ok": True,
            "task": snapshot,
            "handoff_file": str(self._handoff_file),
            "handoff_prompt": handoff_md,
        }

    def complete_task(self, *, task_id: str | None = None, summary: str = "") -> dict[str, Any]:
        with self._lock:
            target_id = task_id or self._active_task_id
            rec = self._tasks.get(target_id) if target_id else None
            if rec is None:
                return {"ok": False, "error": "No active task to complete."}
            now = time.time()
            rec.status = "completed"
            rec.completed_at = now
            rec.updated_at = now
            rec.blockers.clear()
            for step in rec.steps:
                if step.status == "in_progress":
                    step.status = "done"
            msg = summary.strip() or f"任务已完成：{rec.title}"
            rec.focus = "已完成"
            rec.entries.append(
                TaskProgressEntry(
                    entry_id=secrets.token_hex(4),
                    timestamp=now,
                    kind="complete",
                    phase="任务完结",
                    message=msg,
                )
            )
            self._save_locked()
            snapshot = rec.to_dict()

        self._emit_change("task_updated", {"task": snapshot, "active_task_id": self._active_task_id})
        return {"ok": True, "task": snapshot}

    def select_active_task(self, task_id: str | None) -> dict[str, Any] | None:
        with self._lock:
            if not task_id:
                self._active_task_id = None
                self._save_locked()
                snapshot = None
            else:
                rec = self._tasks.get(task_id)
                if rec is None:
                    return None
                self._active_task_id = rec.task_id
                if rec.status == "paused":
                    rec.status = "active"
                rec.updated_at = time.time()
                self._save_locked()
                snapshot = rec.to_dict()
        self._emit_change("task_selected", {"task": snapshot, "active_task_id": self._active_task_id})
        return snapshot

    def delete_task(self, task_id: str) -> bool:
        with self._lock:
            if task_id not in self._tasks:
                return False
            self._tasks.pop(task_id, None)
            if self._active_task_id == task_id:
                remaining = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
                self._active_task_id = remaining[0].task_id if remaining else None
            self._save_locked()
        self._emit_change("task_deleted", {"task_id": task_id, "active_task_id": self._active_task_id})
        return True

    def get_resume_brief(self, task_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            target_id = task_id or self._active_task_id
            rec = self._tasks.get(target_id) if target_id else None
            if rec is None and self._tasks:
                # Fall back to most recently updated non-archived task
                ordered = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
                rec = ordered[0]
            if rec is None:
                return {
                    "ok": True,
                    "has_active_task": False,
                    "message": "No active or recent tasks yet. Call task_begin to start tracking a multi-step task.",
                    "pending_user_notes": [n.to_dict() for n in self._steering_notes if not n.delivered],
                }
            handoff_md = self._render_handoff_markdown_locked(rec)
            recent = [e.to_dict() for e in rec.entries[-8:]]
            return {
                "ok": True,
                "has_active_task": True,
                "task_id": rec.task_id,
                "title": rec.title,
                "goal": rec.goal,
                "workspace": rec.workspace,
                "status": rec.status,
                "focus": rec.focus,
                "progress": rec.progress_summary(),
                "steps": [s.to_dict() for s in rec.steps],
                "key_facts": rec.key_facts[-15:],
                "ruled_out": rec.ruled_out[-10:],
                "decisions": rec.decisions[-10:],
                "touched_files": rec.touched_files[-20:],
                "blockers": rec.blockers[-6:],
                "next_action": rec.next_action,
                "recent_entries": recent,
                "handoff_file": str(self._handoff_file),
                "handoff_prompt": handoff_md,
            }

    def list_tasks(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
            out: list[dict[str, Any]] = []
            for rec in ordered[: max(1, limit)]:
                out.append({
                    "task_id": rec.task_id,
                    "title": rec.title,
                    "goal": rec.goal,
                    "workspace": rec.workspace,
                    "status": rec.status,
                    "focus": rec.focus,
                    "progress": rec.progress_summary(),
                    "updated_at": rec.updated_at,
                    "created_at": rec.created_at,
                    "tool_calls_count": rec.tool_calls_count,
                    "is_active": rec.task_id == self._active_task_id,
                })
            return out

    def get_task(self, task_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            tid = task_id or self._active_task_id
            rec = self._tasks.get(tid) if tid else None
            return rec.to_dict() if rec is not None else None

    def active_task_summary(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._active_task_id:
                return None
            rec = self._tasks.get(self._active_task_id)
            if rec is None:
                return None
            return {
                "task_id": rec.task_id,
                "title": rec.title,
                "status": rec.status,
                "focus": rec.focus,
                "progress": rec.progress_summary(),
                "next_action": rec.next_action,
                "updated_at": rec.updated_at,
            }

    # ---------- Console Steering Queue (User -> Live AI Ear-piece) ----------

    def add_user_note(self, text: str, *, task_id: str | None = None) -> dict[str, Any]:
        clean = text.strip()
        if not clean:
            raise ValueError("Steering note text cannot be empty.")
        now = time.time()
        with self._lock:
            tid = task_id or self._active_task_id
            note = SteeringNote(
                note_id=secrets.token_hex(4),
                timestamp=now,
                text=clean,
                task_id=tid,
                delivered=False,
            )
            self._steering_notes.append(note)
            if len(self._steering_notes) > 100:
                self._steering_notes = self._steering_notes[-100:]

            task_snap: dict[str, Any] | None = None
            if tid and tid in self._tasks:
                rec = self._tasks[tid]
                rec.entries.append(
                    TaskProgressEntry(
                        entry_id=note.note_id,
                        timestamp=now,
                        kind="user_note",
                        phase="控制台插话",
                        message=clean,
                        delivered=False,
                    )
                )
                rec.updated_at = now
                task_snap = rec.to_dict()
            self._save_locked()
            note_dict = note.to_dict()

        self._emit_change("steering_added", {"note": note_dict, "task": task_snap})
        return note_dict

    def pending_user_notes(self) -> list[dict[str, Any]]:
        with self._lock:
            return [n.to_dict() for n in self._steering_notes if not n.delivered]

    def recent_user_notes(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [n.to_dict() for n in self._steering_notes[-limit:]]

    def pop_pending_user_notes(self, *, via_tool: str = "") -> list[dict[str, Any]]:
        """Atomically consume undelivered user steering notes and mark them delivered to the AI."""
        now = time.time()
        delivered_batch: list[dict[str, Any]] = []
        touched_task_snap: dict[str, Any] | None = None
        with self._lock:
            pending = [n for n in self._steering_notes if not n.delivered]
            if not pending:
                return []
            pending_ids = {n.note_id for n in pending}
            for note in pending:
                note.delivered = True
                note.delivered_at = now
                note.delivered_via_tool = via_tool
                delivered_batch.append({
                    "note_id": note.note_id,
                    "sent_at": time.strftime("%H:%M:%S", time.localtime(note.timestamp)),
                    "message": note.text,
                })
                if note.task_id and note.task_id in self._tasks:
                    rec = self._tasks[note.task_id]
                    for entry in rec.entries:
                        if entry.entry_id in pending_ids:
                            entry.delivered = True
                            entry.delivered_via_tool = via_tool
                    touched_task_snap = rec.to_dict()
            self._save_locked()

        self._emit_change(
            "steering_delivered",
            {"notes": delivered_batch, "via_tool": via_tool, "task": touched_task_snap},
        )
        return delivered_batch

    def record_tool_activity(self, *, tool_name: str, touched_path: str | None = None) -> None:
        with self._lock:
            if not self._active_task_id:
                return
            rec = self._tasks.get(self._active_task_id)
            if rec is None or rec.status != "active":
                return
            rec.tool_calls_count += 1
            if touched_path:
                _merge_unique(rec.touched_files, touched_path, max_items=40)
            rec.updated_at = time.time()
            self._save_locked()

    # ---------- Context Spillover (Keep Gemini Web context lean!) ----------

    def spill_oversized_text(
        self,
        text: str,
        *,
        tool_name: str,
        inline_max_chars: int = 16_000,
    ) -> tuple[str, Path | None]:
        """If already-redacted tool output exceeds `inline_max_chars`, save full copy locally and return a compact preview."""
        if inline_max_chars <= 0 or len(text) <= inline_max_chars:
            return text, None

        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        safe_tool = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in tool_name)[:32] or "tool"
        spill_path = self._spillover_dir / f"{ts}_{safe_tool}_{secrets.token_hex(3)}.txt"
        try:
            spill_path.write_text(text, encoding="utf-8")
            self._prune_spillover_files()
        except OSError:
            return text, None

        head_len = int(inline_max_chars * 0.62)
        tail_len = max(1200, int(inline_max_chars * 0.26))
        omitted_chars = max(0, len(text) - head_len - tail_len)
        total_lines = text.count("\n") + 1
        preview = (
            text[:head_len]
            + "\n\n"
            + f"... [WinMCP Guard Context Saver: omitted {omitted_chars} chars ({total_lines} total lines) "
              f"to keep Gemini Web context lean.\n"
            + f"Full scrubbed output saved at: {spill_path}\n"
            + "Use `file_read(path=..., start_line=..., end_line=...)` or `file_grep` to inspect specific sections.] ...\n\n"
            + text[-tail_len:]
        )
        return preview, spill_path

    def _prune_spillover_files(self) -> None:
        try:
            files = sorted(
                self._spillover_dir.glob("*.txt"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for old in files[_MAX_SPILLOVER_FILES:]:
                try:
                    old.unlink()
                except OSError:
                    pass
        except OSError:
            pass
