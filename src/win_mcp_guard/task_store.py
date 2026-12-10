from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _now() -> float:
    return time.time()


def _string_list(value: Any, *, max_items: int = 100) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= max_items:
            break
    return result


@dataclass
class TaskStep:
    index: int
    text: str
    status: str = "pending"

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "text": self.text, "status": self.status}

    @classmethod
    def from_raw(cls, raw: Any) -> "TaskStep | None":
        if isinstance(raw, str):
            return cls(0, raw)
        if not isinstance(raw, dict):
            return None
        try:
            index = int(raw.get("index", 0))
        except (TypeError, ValueError):
            index = 0
        text = str(raw.get("text") or "").strip()
        if not text:
            return None
        return cls(index, text, str(raw.get("status") or "pending"))


@dataclass
class TaskRecord:
    task_id: str
    session_id: str
    title: str
    goal: str
    workspace: str
    focus: str = ""
    steps: list[TaskStep] = field(default_factory=list)
    status: str = "active"
    progress: str = ""
    facts: list[str] = field(default_factory=list)
    dead_ends: list[str] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    blockers: list[str] = field(default_factory=list)
    next_action: str = ""
    created_at: float = field(default_factory=_now)
    updated_at: float = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "session_id": self.session_id,
            "title": self.title,
            "goal": self.goal,
            "workspace": self.workspace,
            "focus": self.focus,
            "steps": [step.to_dict() for step in self.steps],
            "status": self.status,
            "progress": self.progress,
            "facts": self.facts,
            "dead_ends": self.dead_ends,
            "decisions": self.decisions,
            "files": self.files,
            "blockers": self.blockers,
            "next_action": self.next_action,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_ui_dict(self) -> dict[str, Any]:
        data = self.to_dict()
        steps = data["steps"]
        done = sum(1 for step in steps if step["status"] == "done")
        total = len(steps)
        data["steps"] = [
            {"title": step["text"], "status": step["status"], "note": ""}
            for step in steps
        ]
        data["progress"] = {
            "done": done,
            "total": total,
            "percent": int(done * 100 / total) if total else (100 if self.status == "completed" else 0),
        }
        data["key_facts"] = data.pop("facts")
        data["ruled_out"] = data.pop("dead_ends")
        data["touched_files"] = data.pop("files")
        data["entries"] = []
        data["tool_calls_count"] = 0
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskRecord | None":
        task_id = str(data.get("task_id") or "").strip()
        session_id = str(data.get("session_id") or "").strip()
        title = str(data.get("title") or "").strip()
        if not task_id or not title:
            return None
        steps: list[TaskStep] = []
        for raw in data.get("steps") or []:
            step = TaskStep.from_raw(raw)
            if step:
                step.index = len(steps)
                steps.append(step)
        return cls(
            task_id=task_id,
            session_id=session_id,
            title=title,
            goal=str(data.get("goal") or ""),
            workspace=str(data.get("workspace") or ""),
            focus=str(data.get("focus") or ""),
            steps=steps,
            status=str(data.get("status") or "active"),
            progress=str(data.get("progress") or ""),
            facts=_string_list(data.get("facts")),
            dead_ends=_string_list(data.get("dead_ends")),
            decisions=_string_list(data.get("decisions")),
            files=_string_list(data.get("files")),
            blockers=_string_list(data.get("blockers")),
            next_action=str(data.get("next_action") or ""),
            created_at=float(data.get("created_at") or _now()),
            updated_at=float(data.get("updated_at") or _now()),
        )


class TaskStore:
    def __init__(self, state_dir: Path):
        self.state_file = state_dir / "tasks" / "tasks_state.json"
        self.handoffs_dir = state_dir / "tasks" / "handoffs"
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.handoffs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tasks: dict[str, TaskRecord] = {}
        self._custom_instructions = ""
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            try:
                self.state_file.replace(self.state_file.with_suffix(".broken"))
            except OSError:
                pass
            return
        if not isinstance(raw, dict):
            return
        self._custom_instructions = str(raw.get("custom_instructions") or "")
        records = raw.get("tasks")
        if not isinstance(records, dict):
            return
        for value in records.values():
            if not isinstance(value, dict):
                continue
            task = TaskRecord.from_dict(value)
            if task:
                # An MCP session never survives a server restart.
                task.session_id = ""
                self._tasks[task.task_id] = task

    def _save_locked(self) -> None:
        payload = {
            "version": 1,
            "custom_instructions": self._custom_instructions,
            "tasks": {task_id: task.to_dict() for task_id, task in self._tasks.items()},
        }
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_file)
        active_names: set[str] = set()
        for task in self._tasks.values():
            if task.status == "active":
                active_names.add(self._handoff_path(task).name)
                self._write_handoff_locked(task)
            else:
                self._handoff_path(task).unlink(missing_ok=True)
        for old in self.handoffs_dir.glob("*.md"):
            if old.name not in active_names:
                old.unlink(missing_ok=True)

    def _handoff_text(self, task: TaskRecord) -> str:
        lines = [
            f"# {task.title}",
            "",
            f"- Task: `{task.task_id}`",
            f"- Status: {task.status}",
            f"- Workspace: `{task.workspace}`",
            f"- Goal: {task.goal}",
            f"- Focus: {task.focus or '-'}",
            f"- Progress: {task.progress or '-'}",
            f"- Next: {task.next_action or '-'}",
            "",
            "## Steps",
        ]
        for step in task.steps:
            lines.append(f"{step.index + 1}. [{step.status}] {step.text}")
        for name, values in (
            ("Facts", task.facts),
            ("Dead ends", task.dead_ends),
            ("Decisions", task.decisions),
            ("Files", task.files),
            ("Blockers", task.blockers),
        ):
            lines += ["", f"## {name}"]
            lines += [f"- {value}" for value in values] or ["-"]
        lines += [
            "",
            f'> Continue this task with `task_context(Action="resume", TaskId="{task.task_id}")`, then report progress with `task_report`.',
        ]
        return "\n".join(lines) + "\n"

    def _handoff_path(self, task: TaskRecord) -> Path:
        safe_id = "".join(ch for ch in task.task_id if ch.isalnum() or ch in "-_")[:80] or "task"
        return self.handoffs_dir / f"{safe_id}.md"

    def _write_handoff_locked(self, task: TaskRecord) -> None:
        self._handoff_path(task).write_text(self._handoff_text(task), encoding="utf-8")

    def handoff(self, task: TaskRecord) -> str:
        return self._handoff_text(task)

    def _active_locked(self, session_id: str | None = None) -> TaskRecord | None:
        candidates = [t for t in self._tasks.values() if t.status == "active" and (session_id is None or t.session_id == session_id)]
        if not candidates:
            return None
        return max(candidates, key=lambda t: t.updated_at)

    def begin(
        self,
        session_id: str,
        *,
        title: str,
        goal: str,
        steps: Any = None,
        workspace: str = "",
        focus: str = "",
        task_id: str | None = None,
    ) -> TaskRecord:
        title = title.strip()
        if not title:
            raise ValueError("Title is required")
        with self._lock:
            existing = self._tasks.get(task_id or "")
            if existing and existing.session_id != session_id:
                raise PermissionError("task belongs to another session")
            steps_list: list[TaskStep] = []
            raw_steps = steps if isinstance(steps, list) else ([steps] if isinstance(steps, str) else [])
            for raw in raw_steps:
                step = TaskStep.from_raw(raw)
                if step:
                    step.index = len(steps_list)
                    steps_list.append(step)
            task = existing or TaskRecord(
                task_id=task_id or "task-" + uuid.uuid4().hex[:12],
                session_id=session_id,
                title=title,
                goal=goal,
                workspace=workspace,
            )
            task.title = title
            task.goal = goal
            task.workspace = workspace or task.workspace
            task.focus = focus or task.focus
            if steps_list:
                task.steps = steps_list
            task.status = "active"
            task.updated_at = _now()
            self._tasks[task.task_id] = task
            self._save_locked()
            return task

    def report(
        self,
        session_id: str,
        *,
        task_id: str,
        step_index: Any = None,
        progress: str = "",
        focus: str | None = None,
        steps: Any = None,
        facts: Any = None,
        dead_ends: Any = None,
        decisions: Any = None,
        files: Any = None,
        blockers: Any = None,
        next_action: str | None = None,
    ) -> TaskRecord:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.session_id != session_id:
                raise KeyError("task not found")
            if step_index is not None:
                try:
                    index = int(step_index)
                except (TypeError, ValueError) as exc:
                    raise ValueError("StepIndex must be an integer") from exc
                if index < 0 or index >= len(task.steps):
                    raise ValueError("StepIndex is out of range")
                task.steps[index].status = "done"
                if index + 1 < len(task.steps):
                    task.steps[index + 1].status = "in_progress"
            if progress:
                task.progress = str(progress)
            if focus is not None:
                task.focus = str(focus)
            if steps is not None:
                replacements: list[TaskStep] = []
                for raw in steps if isinstance(steps, list) else [steps]:
                    step = TaskStep.from_raw(raw)
                    if step:
                        step.index = len(replacements)
                        replacements.append(step)
                if replacements:
                    task.steps = replacements
            for field_name, value, limit in (
                ("facts", facts, 100),
                ("dead_ends", dead_ends, 50),
                ("decisions", decisions, 50),
                ("files", files, 200),
                ("blockers", blockers, 30),
            ):
                additions = _string_list(value, max_items=limit)
                target: list[str] = getattr(task, field_name)
                for item in additions:
                    if item not in target:
                        target.append(item)
                if len(target) > limit:
                    del target[: len(target) - limit]
            if next_action is not None:
                task.next_action = str(next_action)
            task.updated_at = _now()
            self._save_locked()
            return task

    def context(self, session_id: str, action: str, task_id: str | None = None, limit: int = 20) -> dict[str, Any]:
        action = action.lower().strip()
        limit = max(1, min(int(limit), 100))
        with self._lock:
            task = self._tasks.get(task_id or "") if task_id else self._active_locked(session_id)
            if task and task.session_id != session_id and action != "resume":
                raise KeyError("task not found")
            if action == "list":
                tasks = sorted(
                    [t for t in self._tasks.values() if t.session_id == session_id],
                    key=lambda t: t.updated_at,
                    reverse=True,
                )[:limit]
                return {"ok": True, "action": "list", "tasks": [t.to_dict() for t in tasks]}
            if task is None:
                raise KeyError("no active task")
            if action == "resume":
                if task.session_id != session_id:
                    task.session_id = session_id
                    task.updated_at = _now()
                    self._save_locked()
                return {"ok": True, "action": "resume", "task": task.to_dict(), "handoff": self._handoff_text(task)}
            if action == "checkpoint":
                task.updated_at = _now()
                self._save_locked()
                return {"ok": True, "action": "checkpoint", "task": task.to_dict(), "handoff_path": str(self._handoff_path(task))}
            if action == "complete":
                task.status = "completed"
                task.updated_at = _now()
                self._save_locked()
                return {"ok": True, "action": "complete", "task": task.to_dict()}
            raise ValueError("Action must be resume/checkpoint/complete/list")

    def select(self, session_id: str, task_id: str) -> TaskRecord | None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.session_id not in {"", session_id}:
                return None
            task.session_id = session_id
            task.updated_at = _now()
            self._save_locked()
            return task

    def get(self, session_id: str, task_id: str) -> TaskRecord | None:
        with self._lock:
            task = self._tasks.get(task_id)
            return task if task and task.session_id in {"", session_id} else None

    def active(self, session_id: str) -> TaskRecord | None:
        with self._lock:
            return self._active_locked(session_id)

    def list(self, session_id: str, limit: int = 20, *, include_detached: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            owners = {"", session_id} if include_detached else {session_id}
            tasks = sorted(
                [t for t in self._tasks.values() if t.session_id in owners],
                key=lambda t: t.updated_at,
                reverse=True,
            )[: max(1, min(int(limit), 100))]
            return [t.to_dict() for t in tasks]

    def record_file(self, session_id: str, raw_path: str) -> None:
        task = self.active(session_id)
        if task is None:
            return
        with self._lock:
            if raw_path not in task.files:
                task.files.append(raw_path)
                if len(task.files) > 200:
                    del task.files[: len(task.files) - 200]
                task.updated_at = _now()
                self._save_locked()

    def delete(self, session_id: str, task_id: str) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.session_id not in {"", session_id}:
                return False
            self._tasks.pop(task_id, None)
            self._save_locked()
            return True

    def detach_session(self, session_id: str) -> None:
        with self._lock:
            detached = False
            for task in self._tasks.values():
                if task.session_id == session_id:
                    task.session_id = ""
                    detached = True
            if detached:
                self._save_locked()

    def clear_completed(self, session_id: str) -> int:
        with self._lock:
            removed = [
                task_id
                for task_id, task in self._tasks.items()
                if task.session_id in {"", session_id} and task.status == "completed"
            ]
            for task_id in removed:
                self._tasks.pop(task_id, None)
            if removed:
                self._save_locked()
            return len(removed)

    def custom_instructions(self) -> str:
        with self._lock:
            return self._custom_instructions

    def set_custom_instructions(self, text: str | None) -> str:
        with self._lock:
            self._custom_instructions = (text or "").strip()[:20_000]
            self._save_locked()
            return self._custom_instructions
