from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import threading
import time
import weakref
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

from .json_fast import _orjson as _orjson, dumps_str as _fast_dumps_str, loads as _loads_json
from .tokens import compress_log, estimate_tokens


def _dumps_compact_json(payload: Any) -> str:
    if _orjson is None:
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _fast_dumps_str(payload)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = text.encode("utf-8")
    try:
        tmp.write_bytes(data)
        last_err: OSError | None = None
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.015 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

StepStatus = Literal["pending", "in_progress", "done", "blocked", "skipped"]
TaskStatus = Literal["active", "paused", "completed", "archived"]
EntryKind = Literal["plan", "progress", "checkpoint", "blocker", "complete", "user_note", "ai_reply", "system"]
SteeringMode = Literal["whisper", "reply", "pause"]

_VALID_STEP_STATUSES = frozenset({"pending", "in_progress", "done", "blocked", "skipped"})
_VALID_ENTRY_KINDS = frozenset({"plan", "progress", "checkpoint", "blocker", "complete", "user_note", "ai_reply", "system"})
_VALID_STEERING_MODES = frozenset({"whisper", "reply", "pause"})
_GATE_EXEMPT_TOOLS = frozenset({
    "console_say",
    "task_begin",
    "task_report",
    "task_context",
    "desktop_notify",
    "machine_profile",
})
_STOP_INTENT_RE = re.compile(
    r"(?:停下|停一下|停止|暂停|别做了|别干了|先别做|先停|打住|中断|终止任务|先暂停|不要继续|"
    r"\b(?:stop|pause|halt|abort|cancel\s+task|wait\s+stop)\b)",
    re.IGNORECASE,
)
_NUDGE_INTERVAL = 8
_NUDGE_COOLDOWN_S = 45.0
_NUDGE_IDLE_RESET_S = 300.0
_MAX_TASKS = 40
_MAX_ENTRIES_PER_TASK = 120
_MAX_SPILLOVER_FILES = 40
_MAX_SESSIONS_PERSISTED = 64


def detect_stop_intent(text: str) -> bool:
    return bool(_STOP_INTENT_RE.search(text or ""))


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
    session_id: str | None = None
    mode: SteeringMode = "whisper"
    delivered: bool = False
    replied: bool = False
    delivered_at: float | None = None
    delivered_via_tool: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SteeringNote:
        mode = str(data.get("mode") or "whisper").strip().lower()
        if mode not in _VALID_STEERING_MODES:
            mode = "whisper"
        raw_sid = data.get("session_id")
        sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
        return cls(
            note_id=str(data.get("note_id") or secrets.token_hex(4)),
            timestamp=float(data.get("timestamp") or time.time()),
            text=str(data.get("text") or ""),
            task_id=data.get("task_id") if isinstance(data.get("task_id"), str) else None,
            session_id=sid,
            mode=mode,  # type: ignore[arg-type]
            delivered=bool(data.get("delivered", False)),
            replied=bool(data.get("replied", False)),
            delivered_at=float(data["delivered_at"]) if data.get("delivered_at") is not None else None,
            delivered_via_tool=str(data.get("delivered_via_tool") or ""),
        )


@dataclass
class SessionContext:
    """Isolated per-MCP-session state (bound workspace, active task, silent-nudge streak)."""

    session_id: str
    workspace: str = ""
    active_task_id: str | None = None
    unreported_tool_streak: int = 0
    last_tool_call_mono: float | None = None
    last_console_report_mono: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "workspace": self.workspace,
            "active_task_id": self.active_task_id,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionContext | None:
        sid = str(data.get("session_id") or "").strip()
        if not sid:
            return None
        tid = data.get("active_task_id")
        return cls(
            session_id=sid,
            workspace=str(data.get("workspace") or "").strip(),
            active_task_id=tid if isinstance(tid, str) and tid.strip() else None,
            updated_at=float(data.get("updated_at") or time.time()),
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
    spills: list[dict[str, Any]] = field(default_factory=list)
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
            "spills": list(self.spills[-20:]),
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
            spills=[x for x in (data.get("spills") or []) if isinstance(x, dict)][-20:],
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


def _always_enabled(name: str) -> bool:
    return True


_GUIDANCE = (
    ("file_outline", "Inspect large files with `file_outline` first.", "大文件先用 `file_outline` 看结构。"),
    ("file_grep", "Search with `file_grep(files_only=true)` or `file_grep(cwd='spill:xxxxxx')`.",
     "用 `file_grep(files_only=true)` 搜文件，或用 `file_grep(cwd='spill:xxxxxx')` 搜落盘结果。"),
    ("file_read", "Use `file_read(symbol=...)`, `file_read(paths=[...])` or `file_read(path='spill:xxxxxx')` by range.",
     "用 `file_read(symbol=...)` 精读函数，`file_read(paths=[...])` 批量读，`file_read(path='spill:xxxxxx')` 分段读落盘结果。"),
    ("run_shell", "Batch short commands with `run_shell(commands=[...])`; pass `session='dev'` to keep cwd/env warm across calls.",
     "用 `run_shell(commands=[...])` 合并短命令，传 `session='dev'` 可常驻保留目录与环境变量。"),
    ("run_python", "Combine transforms in `run_python`; pass `session='main'` to keep imports/vars warm across calls.",
     "批量处理优先用 `run_python`，传 `session='main'` 可常驻复用库与变量。"),
    ("job_tail", "Filter logs via `job_tail(grep=..., since_line=...)`.", "用 `job_tail(grep=..., since_line=...)` 查日志。"),
    ("gui_state", "Use `gui_state` for fast text-only UIA targeting (rely on Window Sharing for vision; pass `screenshot=true` only if needed).",
     "桌面控件定位用 `gui_state` 纯文本 UIA 树（看屏交给官方窗口共享，仅按需传 `screenshot=true`）。"),
    ("gui_action", "Chain desktop steps in 1 call via `gui_action(steps=[...], return_state=true)`.",
     "桌面多步操作用 `gui_action(steps=[...], return_state=true)` 一次完成并回看终态。"),
    ("task_begin", "For long multi-chat tasks, optionally register goal and steps once with `task_begin`.",
     "跨对话长任务可用 `task_begin` 登记目标与步骤。"),
    ("task_context", "Use `task_context(action='resume'|'checkpoint'|'complete'|'bind_workspace')` for cross-chat handoff and session workspace isolation.",
     "用 `task_context(action='resume'|'checkpoint'|'complete'|'bind_workspace')` 接续、保存、完成任务或绑定会话工作区。"),
    ("task_report", "At major milestones or blockers, use `task_report` to save facts and ruled-out paths.",
     "关键里程碑或遇阻时，用 `task_report` 简短记录结论、进展与已排除路径。"),
    ("console_say", "Reply immediately to live console messages via `console_say(message=...)`.",
     "收到控制台消息时，立即用 `console_say(message=...)` 回复。"),
)


def build_mcp_server_instructions(is_tool_enabled: Callable[[str], bool] = _always_enabled) -> str:
    return "\n".join([
        "WinMCP Guard: prioritize [LIVE USER MESSAGE] and `_console_user_notes`. On [USER PAUSED TASK], "
        "STOP execution and reply in web chat. Never rewrite >200-line documents verbatim.",
        *(english for name, english, _ in _GUIDANCE if is_tool_enabled(name)),
    ])


def build_gemini_user_prompt_snippet(is_tool_enabled: Callable[[str], bool] = _always_enabled) -> str:
    return "\n".join([
        "你通过 WinMCP Guard 连接我的本地 Windows 电脑。优先处理控制台留言；收到叫停指令立即停手并在网页主框回复。严禁逐字重写超 200 行大文件。",
        *(chinese for name, _, chinese in _GUIDANCE if is_tool_enabled(name)),
    ])


class TaskContinuityStore:
    """Persistent task board, live progress stream, handoff snapshot builder, and steering queue."""

    def __init__(
        self,
        state_dir: Path,
        *,
        flush_interval_s: float = 2.5,
        max_spillover_files: int = 200,
        max_spillover_bytes: int = 500_000_000,
        is_tool_enabled: Callable[[str], bool] = _always_enabled,
        nudge_enabled: bool = True,
        nudge_interval: int = _NUDGE_INTERVAL,
        nudge_cooldown_s: float = _NUDGE_COOLDOWN_S,
        nudge_idle_reset_s: float = _NUDGE_IDLE_RESET_S,
    ):
        self._is_tool_enabled = is_tool_enabled
        self._state_dir = state_dir
        self._tasks_dir = state_dir / "tasks"
        self._spillover_dir = state_dir / "spillover"
        self._tasks_dir.mkdir(parents=True, exist_ok=True)
        self._spillover_dir.mkdir(parents=True, exist_ok=True)
        self._state_file = self._tasks_dir / "tasks_state.json"
        self._handoff_file = self._tasks_dir / "active_handoff.md"
        self._custom_prompt_file = self._tasks_dir / "custom_instructions.txt"

        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._tasks: dict[str, TaskRecord] = {}
        self._active_task_id: str | None = None
        self._sessions: dict[str, SessionContext] = {}
        self._steering_notes: list[SteeringNote] = []
        self._ai_paused: bool = False
        self._pause_reason: str = ""
        self._paused_at: float | None = None
        self._unreported_tool_streak: int = 0
        self._last_tool_call_mono: float | None = None
        self._last_console_report_mono: float = time.monotonic()
        self._nudge_enabled: bool = bool(nudge_enabled)
        self._nudge_interval: int = max(1, int(nudge_interval))
        self._nudge_cooldown_s: float = max(0.0, float(nudge_cooldown_s))
        self._nudge_idle_reset_s: float = max(1.0, float(nudge_idle_reset_s))
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._custom_prompt_cache: tuple[str, bool] | None = None

        self._flush_interval_s: float = max(0.05, float(flush_interval_s))
        self._max_spillover_files: int = max(1, int(max_spillover_files))
        self._max_spillover_bytes: int = max(0, int(max_spillover_bytes))
        self._spill_lock = threading.Lock()
        self._spill_index: list[tuple[float, int, Path]] = []
        self._load_spillover_index()
        self._dirty: bool = False
        self._dirty_handoff: bool = False
        self._gen: int = 0
        self._urgent_gen: int = 0
        self._saved_gen: int = 0
        self._flush_waiting: int = 0
        self._flush_timer: threading.Timer | None = None
        self._urgent = threading.Event()
        self._writer_stop = threading.Event()
        self._closed = False

        self._load()

        self._writer = threading.Thread(
            target=self._writer_loop,
            name="wmg-task-writer",
            daemon=True,
        )
        self._writer.start()

        self_ref = weakref.ref(self)

        def _flush_at_exit() -> None:
            inst = self_ref()
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass

        atexit.register(_flush_at_exit)

    @property
    def spillover_dir(self) -> Path:
        return self._spillover_dir

    # ---------- Lightweight Per-Session Context Isolation ----------

    @staticmethod
    def _norm_sid(session_id: str | None) -> str | None:
        if not session_id:
            return None
        clean = str(session_id).strip()
        return clean or None

    def _get_or_create_session_locked(self, session_id: str) -> SessionContext:
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = SessionContext(session_id=session_id)
            self._sessions[session_id] = sess
            if len(self._sessions) > _MAX_SESSIONS_PERSISTED:
                oldest = min(self._sessions.values(), key=lambda s: s.updated_at)
                if oldest.session_id != session_id:
                    self._sessions.pop(oldest.session_id, None)
        sess.updated_at = time.time()
        return sess

    def _task_owned_by_other_session_locked(self, task_id: str, session_id: str) -> bool:
        for sid, sess in self._sessions.items():
            if sid != session_id and sess.active_task_id == task_id:
                return True
        return False

    def _resolve_target_task_id_locked(
        self,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        allow_fallback_global: bool = False,
    ) -> str | None:
        if task_id:
            return task_id
        sid = self._norm_sid(session_id)
        if sid is not None:
            sess = self._sessions.get(sid)
            if sess is not None and sess.active_task_id and sess.active_task_id in self._tasks:
                return sess.active_task_id
            if self._active_task_id and self._active_task_id in self._tasks:
                if allow_fallback_global or not self._task_owned_by_other_session_locked(self._active_task_id, sid):
                    return self._active_task_id
            return None
        return self._active_task_id

    def _note_matches_session_locked(self, note: SteeringNote, sid: str | None) -> bool:
        if note.session_id is not None:
            return sid is not None and note.session_id == sid
        # Note has no explicit session_id (e.g. sent from desktop console): if bound to a task
        # owned by another active session, prevent unrelated sessions from stealing it.
        if sid is not None and note.task_id and self._task_owned_by_other_session_locked(note.task_id, sid):
            return False
        return True

    def find_session_for_task(self, task_id: str | None = None) -> str | None:
        """Return the most recently active MCP session owning `task_id` (or the active task)."""
        with self._lock:
            tid = task_id or self._active_task_id
            if not tid:
                return None
            matches = [s for s in self._sessions.values() if s.active_task_id == tid]
            if not matches:
                return None
            matches.sort(key=lambda s: s.updated_at, reverse=True)
            return matches[0].session_id

    def bind_session_workspace(self, session_id: str, workspace: str | Path) -> dict[str, Any]:
        sid = self._norm_sid(session_id)
        if not sid:
            raise ValueError("session_id is required to bind a session workspace")
        ws_str = str(workspace).strip()
        with self._lock:
            sess = self._get_or_create_session_locked(sid)
            sess.workspace = ws_str
            self._mark_dirty_locked(urgent=False, handoff=False)
            return {"ok": True, "session_id": sid, "workspace": ws_str}

    def get_session_workspace(self, session_id: str | None) -> Path | None:
        sid = self._norm_sid(session_id)
        if not sid:
            return None
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is not None and sess.workspace:
                return Path(sess.workspace)
            return None

    def clear_session(self, session_id: str | None) -> bool:
        sid = self._norm_sid(session_id)
        if not sid:
            return False
        with self._lock:
            removed = self._sessions.pop(sid, None)
            if removed is not None:
                self._mark_dirty_locked(urgent=False, handoff=False)
                return True
            return False

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)
            return [
                {
                    "session_id": s.session_id,
                    "workspace": s.workspace,
                    "active_task_id": s.active_task_id,
                    "unreported_tool_streak": s.unreported_tool_streak,
                    "updated_at": s.updated_at,
                }
                for s in ordered
            ]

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
            raw = _loads_json(self._state_file.read_bytes())
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        with self._lock:
            self._tasks.clear()
            for item in raw.get("tasks") or []:
                if isinstance(item, dict):
                    rec = TaskRecord.from_dict(item)
                    self._tasks[rec.task_id] = rec
            active_id = raw.get("active_task_id")
            self._active_task_id = active_id if isinstance(active_id, str) and active_id in self._tasks else None
            self._sessions.clear()
            for s_item in raw.get("sessions") or []:
                if isinstance(s_item, dict):
                    sc = SessionContext.from_dict(s_item)
                    if sc is not None:
                        if sc.active_task_id and sc.active_task_id not in self._tasks:
                            sc.active_task_id = None
                        self._sessions[sc.session_id] = sc
            self._steering_notes = [
                SteeringNote.from_dict(n)
                for n in (raw.get("steering_notes") or [])
                if isinstance(n, dict)
            ][-100:]
            self._ai_paused = bool(raw.get("ai_paused", False))
            self._pause_reason = str(raw.get("pause_reason") or "")
            self._paused_at = float(raw["paused_at"]) if raw.get("paused_at") is not None else None

    def _cancel_flush_timer_locked(self) -> None:
        timer = self._flush_timer
        self._flush_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_flush_locked(self) -> None:
        if self._flush_timer is not None or self._closed:
            return
        self_ref = weakref.ref(self)

        def _timer_cb() -> None:
            inst = self_ref()
            if inst is not None:
                try:
                    with inst._lock:
                        inst._flush_timer = None
                        if inst._dirty:
                            inst._urgent_gen = max(inst._urgent_gen, inst._gen)
                            inst._urgent.set()
                except Exception:
                    pass

        timer = threading.Timer(self._flush_interval_s, _timer_cb)
        timer.daemon = True
        timer.name = "wmg-task-flush"
        self._flush_timer = timer
        timer.start()

    def _mark_dirty_locked(self, *, urgent: bool, handoff: bool = True) -> None:
        self._gen += 1
        self._dirty = True
        self._dirty_handoff = self._dirty_handoff or handoff
        if urgent:
            self._cancel_flush_timer_locked()
            self._urgent_gen = self._gen
            if not self._closed:
                self._urgent.set()
        else:
            self._schedule_flush_locked()

    def _build_snapshot_payload_locked(self) -> tuple[int, dict[str, Any], str | None]:
        # Keep bounded task history (most recently updated first)
        if len(self._tasks) > _MAX_TASKS:
            ordered = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
            keep_ids = {t.task_id for t in ordered[:_MAX_TASKS]}
            if self._active_task_id:
                keep_ids.add(self._active_task_id)
            for s in self._sessions.values():
                if s.active_task_id:
                    keep_ids.add(s.active_task_id)
            for tid in list(self._tasks.keys()):
                if tid not in keep_ids:
                    self._tasks.pop(tid, None)

        if len(self._sessions) > _MAX_SESSIONS_PERSISTED:
            ordered_s = sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)
            keep_sids = {s.session_id for s in ordered_s[:_MAX_SESSIONS_PERSISTED]}
            for sid in list(self._sessions.keys()):
                if sid not in keep_sids:
                    self._sessions.pop(sid, None)

        ordered_tasks = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
        ordered_sessions = sorted(self._sessions.values(), key=lambda s: s.updated_at, reverse=True)
        payload = {
            "active_task_id": self._active_task_id,
            "ai_paused": self._ai_paused,
            "pause_reason": self._pause_reason,
            "paused_at": self._paused_at,
            "tasks": [t.to_dict() for t in ordered_tasks],
            "sessions": [s.to_dict() for s in ordered_sessions],
            "steering_notes": [n.to_dict() for n in self._steering_notes[-100:]],
        }
        handoff_md: str | None = None
        if self._dirty_handoff:
            active = self._tasks.get(self._active_task_id) if self._active_task_id else None
            if active is not None:
                handoff_md = self._render_handoff_markdown_locked(active)
            self._dirty_handoff = False
        return self._gen, payload, handoff_md

    def _write_snapshot_once(self, *, require_urgent: bool = False) -> bool:
        with self._io_lock:
            with self._lock:
                if not self._dirty:
                    return False
                if require_urgent and self._saved_gen >= self._urgent_gen:
                    return False
                gen, payload, handoff_md = self._build_snapshot_payload_locked()
            if gen <= self._saved_gen:
                return False

            data = _dumps_compact_json(payload)
            _atomic_write_text(self._state_file, data)
            if handoff_md is not None:
                try:
                    _atomic_write_text(self._handoff_file, handoff_md)
                except OSError:
                    pass

            with self._lock:
                self._saved_gen = max(self._saved_gen, gen)
                if self._gen == gen:
                    self._dirty = False
            return True

    def _writer_loop(self) -> None:
        while not self._writer_stop.is_set():
            self._urgent.wait(timeout=5.0)
            self._urgent.clear()
            if self._writer_stop.is_set():
                break
            if self._flush_waiting > 0:
                continue
            try:
                self._write_snapshot_once(require_urgent=True)
            except Exception:
                pass

    def flush(self) -> bool:
        """Synchronously persist any pending task state changes immediately."""
        with self._lock:
            self._cancel_flush_timer_locked()
            if not self._dirty:
                return False
            self._flush_waiting += 1
        try:
            return self._write_snapshot_once(require_urgent=False)
        finally:
            with self._lock:
                self._flush_waiting = max(0, self._flush_waiting - 1)

    def close(self, timeout: float = 2.0) -> None:
        """Flush pending changes and stop the background writer thread cleanly."""
        with self._lock:
            self._closed = True
            self._cancel_flush_timer_locked()
        self._writer_stop.set()
        self._urgent.set()
        if self._writer.is_alive() and threading.current_thread() is not self._writer:
            self._writer.join(timeout=timeout)
        try:
            self.flush()
        except Exception:
            pass

    def _save_locked(self, *, write_handoff: bool = True) -> None:
        """Schedule an immediate async snapshot write (lock-free JSON dump + disk I/O off caller thread)."""
        self._mark_dirty_locked(urgent=True, handoff=write_handoff)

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

        if self._is_tool_enabled("task_context"):
            lines.append(f'\n> 请先调用 `task_context(action="resume", task_id="{task.task_id}")` 接续以上工作。')
        if self._is_tool_enabled("task_report"):
            lines.append("> 按阶段调用 `task_report` 实时汇报进度。")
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
        session_id: str | None = None,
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

        sid = self._norm_sid(session_id)
        now = time.time()
        with self._lock:
            # Pause only THIS session's previous active task (never another concurrent session's task!)
            if sid is not None:
                sess = self._get_or_create_session_locked(sid)
                prev_tid = sess.active_task_id
            else:
                sess = None
                prev_tid = self._active_task_id
            if prev_tid and prev_tid != task_id:
                prev = self._tasks.get(prev_tid)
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
            mono_now = time.monotonic()
            if sess is not None:
                sess.active_task_id = rec.task_id
                if rec.workspace:
                    sess.workspace = rec.workspace
                sess.unreported_tool_streak = 0
                sess.last_console_report_mono = mono_now
                sess.updated_at = now
            self._unreported_tool_streak = 0
            self._last_console_report_mono = mono_now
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
        session_id: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        entry_kind: EntryKind = kind if kind in _VALID_ENTRY_KINDS else "progress"  # type: ignore[assignment]
        sid = self._norm_sid(session_id)

        with self._lock:
            target_id = self._resolve_target_task_id_locked(task_id=task_id, session_id=sid)
            rec = self._tasks.get(target_id) if target_id else None
            if task_id is None and rec is not None and rec.status in {"completed", "archived"}:
                rec = None
            if rec is None:
                # Auto-create an active task so reporting never fails mid-flight
                auto_title = focus.strip() or (report.strip()[:48] if report.strip() else "进行中的连续任务")
                tid = f"t-{time.strftime('%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(2)}"
                ws = ""
                if sid is not None and sid in self._sessions:
                    ws = self._sessions[sid].workspace
                rec = TaskRecord(
                    task_id=tid,
                    title=auto_title,
                    goal=report.strip() or auto_title,
                    workspace=ws,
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

            step_warning: str | None = None
            if steps is not None:
                parsed: list[TaskStep] = []
                for raw in steps:
                    st = TaskStep.from_raw(raw)
                    if st is not None:
                        parsed.append(st)
                if parsed:
                    rec.steps = parsed
            elif step_index is not None:
                if 1 <= step_index <= len(rec.steps):
                    target_step = rec.steps[step_index - 1]
                    if step_status and step_status.strip().lower() in _VALID_STEP_STATUSES:
                        target_step.status = step_status.strip().lower()  # type: ignore[assignment]
                    if step_note is not None:
                        target_step.note = step_note.strip()
                elif not rec.steps:
                    step_warning = f"step_index={step_index} ignored because this task has no steps defined yet."
                else:
                    step_warning = (
                        f"step_index={step_index} is out of range (step_index is 1-based: valid 1..{len(rec.steps)}); "
                        "no step was updated."
                    )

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
            mono_now = time.monotonic()
            if sid is not None:
                sess = self._get_or_create_session_locked(sid)
                sess.active_task_id = rec.task_id
                sess.unreported_tool_streak = 0
                sess.last_console_report_mono = mono_now
                sess.updated_at = now
            self._unreported_tool_streak = 0
            self._last_console_report_mono = mono_now
            self._save_locked()
            snapshot = rec.to_dict()
            if step_warning:
                snapshot["step_warning"] = step_warning

        self._emit_change("task_updated", {"task": snapshot, "active_task_id": self._active_task_id})
        return snapshot

    def checkpoint_task(
        self,
        *,
        task_id: str | None = None,
        summary: str = "",
        next_action: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target_id = self._resolve_target_task_id_locked(task_id=task_id, session_id=session_id)
            rec = self._tasks.get(target_id) if target_id else None
            if task_id is None and rec is not None and rec.status in {"completed", "archived"}:
                rec = None
            if rec is None:
                hint = " Call task_begin first." if self._is_tool_enabled("task_begin") else ""
                return {"ok": False, "error": "No active task found." + hint}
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
            self._mark_dirty_locked(urgent=True, handoff=False)
            handoff_md = self._render_handoff_markdown_locked(rec)
            snapshot = rec.to_dict()

        try:
            _atomic_write_text(self._handoff_file, handoff_md)
        except OSError:
            pass
        self._emit_change("task_updated", {"task": snapshot, "active_task_id": self._active_task_id})
        return {
            "ok": True,
            "task": snapshot,
            "handoff_file": str(self._handoff_file),
            "handoff_prompt": handoff_md,
        }

    def complete_task(
        self,
        *,
        task_id: str | None = None,
        summary: str = "",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        sid = self._norm_sid(session_id)
        with self._lock:
            target_id = self._resolve_target_task_id_locked(task_id=task_id, session_id=sid)
            rec = self._tasks.get(target_id) if target_id else None
            if task_id is None and rec is not None and rec.status in {"completed", "archived"}:
                rec = None
            if rec is None:
                return {"ok": False, "error": "No active task to complete."}
            now = time.time()
            rec.status = "completed"
            rec.completed_at = now
            rec.updated_at = now
            rec.blockers.clear()
            rec.next_action = ""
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
            mono_now = time.monotonic()
            for s in self._sessions.values():
                if s.active_task_id == rec.task_id:
                    s.active_task_id = None
            if sid is not None and sid in self._sessions:
                self._sessions[sid].unreported_tool_streak = 0
                self._sessions[sid].last_console_report_mono = mono_now
                self._sessions[sid].updated_at = now
            self._unreported_tool_streak = 0
            self._last_console_report_mono = mono_now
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
            for s in self._sessions.values():
                if s.active_task_id == task_id:
                    s.active_task_id = None
            if self._active_task_id == task_id:
                remaining = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
                self._active_task_id = remaining[0].task_id if remaining else None
            self._save_locked()
        self._emit_change("task_deleted", {"task_id": task_id, "active_task_id": self._active_task_id})
        return True

    def clear_completed_tasks(self) -> int:
        with self._lock:
            to_remove = [tid for tid, rec in self._tasks.items() if rec.status in {"completed", "archived"}]
            if not to_remove:
                return 0
            removed_set = set(to_remove)
            for tid in to_remove:
                self._tasks.pop(tid, None)
            for s in self._sessions.values():
                if s.active_task_id in removed_set:
                    s.active_task_id = None
            if self._active_task_id in removed_set:
                remaining = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
                self._active_task_id = remaining[0].task_id if remaining else None
            self._save_locked()
        self._emit_change("task_deleted", {"cleared_count": len(to_remove), "active_task_id": self._active_task_id})
        return len(to_remove)

    # ---------- Editable Global Instructions ----------

    def get_custom_instructions(self) -> tuple[str, bool]:
        """Return (prompt_text, is_customized) using in-memory cache."""
        with self._lock:
            if self._custom_prompt_cache is not None:
                return self._custom_prompt_cache
            if self._custom_prompt_file.exists():
                try:
                    raw = self._custom_prompt_file.read_text(encoding="utf-8").strip()
                    if raw:
                        self._custom_prompt_cache = (raw, True)
                        return self._custom_prompt_cache
                except OSError:
                    pass
            return build_gemini_user_prompt_snippet(self._is_tool_enabled), False

    def set_custom_instructions(self, text: str | None) -> tuple[str, bool]:
        clean = (text or "").strip()
        with self._lock:
            if not clean:
                if self._custom_prompt_file.exists():
                    try:
                        self._custom_prompt_file.unlink()
                    except OSError:
                        pass
                result = (build_gemini_user_prompt_snippet(self._is_tool_enabled), False)
            else:
                self._custom_prompt_file.write_text(clean + "\n", encoding="utf-8")
                result = (clean, True)
            self._custom_prompt_cache = result if clean else None
        self._emit_change("instructions_updated", {"is_customized": result[1]})
        return result

    def build_effective_mcp_instructions(self) -> str:
        base = build_mcp_server_instructions(self._is_tool_enabled)
        prompt_text, is_custom = self.get_custom_instructions()
        if not is_custom:
            return base
        return base + "\n\nUser Custom Global Instructions:\n" + prompt_text

    def get_handoff_markdown(self, task_id: str | None = None) -> str:
        """Render copyable Markdown handoff sheet for the desktop console without building a full resume payload."""
        with self._lock:
            target_id = task_id or self._active_task_id
            rec = self._tasks.get(target_id) if target_id else None
            if task_id is None and rec is not None and rec.status in {"completed", "archived"}:
                rec = None
            if rec is None:
                return ""
            return self._render_handoff_markdown_locked(rec)

    def get_resume_brief(
        self,
        task_id: str | None = None,
        *,
        include_handoff: bool = False,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        sid = self._norm_sid(session_id)
        with self._lock:
            target_id = self._resolve_target_task_id_locked(
                task_id=task_id,
                session_id=sid,
                allow_fallback_global=True,
            )
            rec = self._tasks.get(target_id) if target_id else None
            if rec is None and self._tasks:
                # Fall back to most recently updated non-archived task
                ordered = sorted(self._tasks.values(), key=lambda t: t.updated_at, reverse=True)
                rec = ordered[0]
            if rec is None:
                return {
                    "ok": True,
                    "has_active_task": False,
                    "message": "No active or recent tasks yet." + (
                        " Call task_begin to start tracking a multi-step task." if self._is_tool_enabled("task_begin") else ""
                    ),
                    "pending_user_notes": [
                        n.to_dict()
                        for n in self._steering_notes
                        if not n.delivered and self._note_matches_session_locked(n, sid)
                    ],
                }
            recent = [e.to_dict() for e in rec.entries[-8:]]
            brief: dict[str, Any] = {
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
            }
            if rec.spills:
                brief["recent_spills"] = list(rec.spills[-5:])
            if include_handoff:
                brief["handoff_prompt"] = self._render_handoff_markdown_locked(rec)
            return brief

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

    def active_task_summary(self, *, session_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            tid = self._resolve_target_task_id_locked(session_id=session_id)
            if not tid:
                return None
            rec = self._tasks.get(tid)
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

    # ---------- Console Steering Queue, Live AI Reply & Execution Pause/Reply Gates ----------

    def get_control_state(self) -> dict[str, Any]:
        with self._lock:
            unreplied = [n for n in self._steering_notes if n.mode in {"reply", "pause"} and not n.replied]
            return {
                "ai_paused": self._ai_paused,
                "pause_reason": self._pause_reason,
                "paused_at": self._paused_at,
                "unreplied_count": len(unreplied),
                "unreported_streak": self._unreported_tool_streak,
            }

    def pause_ai(self, reason: str = "") -> dict[str, Any]:
        clean = reason.strip() or "用户在本地控制台暂停了任务执行"
        now = time.time()
        with self._lock:
            self._ai_paused = True
            self._pause_reason = clean
            self._paused_at = now
            task_snap: dict[str, Any] | None = None
            if self._active_task_id and self._active_task_id in self._tasks:
                rec = self._tasks[self._active_task_id]
                rec.entries.append(
                    TaskProgressEntry(
                        entry_id=secrets.token_hex(4),
                        timestamp=now,
                        kind="system",
                        phase="急刹车已开启",
                        message=f"已锁定 AI 执行类工具：{clean}",
                    )
                )
                rec.updated_at = now
                task_snap = rec.to_dict()
            self._save_locked()
            ctrl = self.get_control_state()
        self._emit_change("control_updated", {"control": ctrl, "task": task_snap})
        return ctrl

    def resume_ai(self, note: str = "") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            was_paused = self._ai_paused
            self._ai_paused = False
            self._pause_reason = ""
            self._paused_at = None
            # Also unlock any lingering reply-gates when user explicitly hits resume
            for n in self._steering_notes:
                if n.mode in {"reply", "pause"} and not n.replied:
                    n.replied = True
                    n.delivered = True
                    n.delivered_at = now
                    n.delivered_via_tool = n.delivered_via_tool or "user_resume"
            task_snap: dict[str, Any] | None = None
            if self._active_task_id and self._active_task_id in self._tasks and (was_paused or note.strip()):
                rec = self._tasks[self._active_task_id]
                rec.entries.append(
                    TaskProgressEntry(
                        entry_id=secrets.token_hex(4),
                        timestamp=now,
                        kind="system",
                        phase="已恢复执行",
                        message=note.strip() or "已解除工具执行锁定，Gemini 可继续推进任务。",
                    )
                )
                rec.updated_at = now
                task_snap = rec.to_dict()
            self._save_locked()
            ctrl = self.get_control_state()
        self._emit_change("control_updated", {"control": ctrl, "task": task_snap})
        return ctrl

    def add_user_note(
        self,
        text: str,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
        mode: str = "whisper",
    ) -> dict[str, Any]:
        clean = text.strip()
        if not clean:
            raise ValueError("Steering note text cannot be empty.")

        norm_mode = mode.strip().lower()
        if norm_mode == "auto":
            resolved_mode: SteeringMode = "pause" if detect_stop_intent(clean) else "reply"
        elif norm_mode in _VALID_STEERING_MODES:
            resolved_mode = norm_mode  # type: ignore[assignment]
        else:
            resolved_mode = "whisper"

        sid = self._norm_sid(session_id)
        now = time.time()
        with self._lock:
            tid = self._resolve_target_task_id_locked(task_id=task_id, session_id=sid)
            note = SteeringNote(
                note_id=secrets.token_hex(4),
                timestamp=now,
                text=clean,
                task_id=tid,
                session_id=sid,
                mode=resolved_mode,
                delivered=False,
                replied=(resolved_mode == "whisper"),
            )
            self._steering_notes.append(note)
            if len(self._steering_notes) > 100:
                self._steering_notes = self._steering_notes[-100:]

            if resolved_mode == "pause":
                self._ai_paused = True
                self._pause_reason = clean
                self._paused_at = now

            task_snap: dict[str, Any] | None = None
            if tid and tid in self._tasks:
                rec = self._tasks[tid]
                phase_label = {
                    "pause": "紧急叫停并喊话",
                    "reply": "控制台对话",
                    "whisper": "后台耳返",
                }[resolved_mode]
                rec.entries.append(
                    TaskProgressEntry(
                        entry_id=note.note_id,
                        timestamp=now,
                        kind="user_note",
                        phase=phase_label,
                        message=clean,
                        delivered=False,
                    )
                )
                rec.updated_at = now
                task_snap = rec.to_dict()
            self._save_locked()
            note_dict = note.to_dict()
            ctrl = self.get_control_state()

        self._emit_change("steering_added", {"note": note_dict, "task": task_snap, "control": ctrl})
        return note_dict

    def record_ai_reply(
        self,
        message: str,
        *,
        task_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a direct conversational reply from the AI into the desktop console and release reply-gates."""
        clean = message.strip()
        if not clean:
            raise ValueError("message is required")
        sid = self._norm_sid(session_id)
        now = time.time()
        with self._lock:
            target_id = self._resolve_target_task_id_locked(task_id=task_id, session_id=sid)
            rec = self._tasks.get(target_id) if target_id else None
            if task_id is None and rec is not None and rec.status in {"completed", "archived"}:
                rec = None
            if rec is None:
                tid = f"t-{time.strftime('%m%d-%H%M%S', time.localtime(now))}-{secrets.token_hex(2)}"
                rec = TaskRecord(
                    task_id=tid,
                    title="控制台实时对话",
                    goal="与 Gemini 在本地桌面控制台实时沟通",
                    status="active",
                    focus="实时对话中",
                    created_at=now,
                    updated_at=now,
                )
                self._tasks[tid] = rec
                self._active_task_id = tid

            rec.entries.append(
                TaskProgressEntry(
                    entry_id=secrets.token_hex(4),
                    timestamp=now,
                    kind="ai_reply",
                    phase="Gemini 回复",
                    message=clean,
                    delivered=True,
                )
            )
            if len(rec.entries) > _MAX_ENTRIES_PER_TASK:
                rec.entries = rec.entries[-_MAX_ENTRIES_PER_TASK:]

            # Mark matching awaiting user messages as delivered & replied (unlocks reply-gate; pause lock remains until user resumes!)
            answered_ids: set[str] = set()
            for n in self._steering_notes:
                if not n.replied or not n.delivered:
                    if sid is not None:
                        matched = self._note_matches_session_locked(n, sid)
                    else:
                        # Unscoped console_say must NEVER wipe private steering notes owned by explicit MCP sessions!
                        matched = (n.session_id is None) and (n.task_id is None or n.task_id == rec.task_id)
                    if matched:
                        n.delivered = True
                        n.replied = True
                        n.delivered_at = now
                        n.delivered_via_tool = "console_say"
                        answered_ids.add(n.note_id)
            if answered_ids:
                for entry in rec.entries:
                    if entry.entry_id in answered_ids:
                        entry.delivered = True
                        entry.delivered_via_tool = "console_say"

            mono_now = time.monotonic()
            if sid is not None:
                sess = self._get_or_create_session_locked(sid)
                sess.active_task_id = rec.task_id
                sess.unreported_tool_streak = 0
                sess.last_console_report_mono = mono_now
                sess.updated_at = now
            self._unreported_tool_streak = 0
            self._last_console_report_mono = mono_now
            rec.updated_at = now
            self._save_locked()
            snapshot = rec.to_dict()
            ctrl = self.get_control_state()

        self._emit_change("ai_replied", {"task": snapshot, "control": ctrl, "active_task_id": self._active_task_id})
        return {
            "ok": True,
            "task_id": snapshot["task_id"],
            "ai_paused": ctrl["ai_paused"],
            "answered_user_messages": len(answered_ids),
            "next_guidance": (
                "Your reply is now visible to the user in the local desktop console. "
                + (
                    "Execution tools remain PAUSED by the user. Do NOT call file/shell/browser tools — "
                    "stop calling tools now and reply directly in the main web chat while waiting for the user to resume."
                    if ctrl["ai_paused"]
                    else "Tool permissions are unlocked. You may continue or adapt your plan based on the user's message."
                )
            ),
        }

    def _is_large_write_call(self, tool_name: str, arguments: dict[str, Any] | None) -> bool:
        if not arguments:
            return False
        if tool_name == "file_write":
            return len(str(arguments.get("content") or "")) >= 2000
        if tool_name == "file_patch":
            return len(str(arguments.get("patch") or "")) >= 2000
        return False

    def peek_unreplied_reply_notes(self, *, session_id: str | None = None) -> list[str]:
        sid = self._norm_sid(session_id)
        with self._lock:
            return [
                n.text
                for n in self._steering_notes
                if n.mode == "reply" and not n.replied and self._note_matches_session_locked(n, sid)
            ]

    def check_execution_gate(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Gate non-communication tools when the user paused execution or sent a reply-required console message."""
        if tool_name in _GATE_EXEMPT_TOOLS:
            return None

        sid = self._norm_sid(session_id)
        now = time.time()
        with self._lock:
            if self._ai_paused:
                unreplied_msgs = [
                    n.text
                    for n in self._steering_notes
                    if n.mode in {"pause", "reply"} and not n.replied and self._note_matches_session_locked(n, sid)
                ]
                latest = unreplied_msgs[-1] if unreplied_msgs else self._pause_reason
                msg = (
                    f"[WinMCP Guard USER PAUSED TASK] Execution tool '{tool_name}' was NOT executed because the user "
                    f"paused the current task from the local desktop console.\n"
                    f"User's message: \"{latest}\"\n"
                    "MANDATORY ACTION:\n"
                    "1. STOP executing original task steps — all file/shell/python/gui/browser execution tools are LOCKED until the user clicks Resume.\n"
                    "2. Reply in the main web chat and wait for further instructions."
                )
                if self._is_tool_enabled("console_say"):
                    msg += "\nAcknowledge the pause via `console_say(message=...)`."
                return {"blocked": True, "gate": "paused", "user_message": latest, "message": msg}

            unreplied = [
                n
                for n in self._steering_notes
                if n.mode == "reply" and not n.replied and self._note_matches_session_locked(n, sid)
            ]
            if unreplied and self._is_tool_enabled("console_say"):
                # Speed optimization: for non-pause chat questions, let large file writes (>=2000 chars)
                # finish cleanly instead of discarding minutes of LLM output; reply-gate fires on the next call!
                if self._is_large_write_call(tool_name, arguments):
                    return None

                # Mark as delivered (seen by AI), but keep replied=False until AI calls console_say
                delivered_ids = {n.note_id for n in unreplied}
                for n in unreplied:
                    n.delivered = True
                    n.delivered_at = now
                    n.delivered_via_tool = f"gate:{tool_name}"
                joined = "\n".join(f"- \"{n.text}\"" for n in unreplied)
                msg = (
                    f"[WinMCP Guard LIVE USER MESSAGE — NOT A SYSTEM ERROR] Your tool call '{tool_name}' was PAUSED "
                    "(not executed yet) because the user just spoke to you in the local desktop console:\n"
                    f"{joined}\n\n"
                    "REQUIRED ACTION:\n"
                    "1. First call `console_say(message=\"...\")` to directly reply to the user in the desktop console.\n"
                    "2. If the user asked you to stop, pause, or switch topics, STOP calling execution tools after replying so you can speak directly in the main web chat.\n"
                    "3. Otherwise, as soon as you call `console_say`, tool execution unlocks automatically and you may retry or adjust your next step."
                )
                target_tid = self._resolve_target_task_id_locked(session_id=sid)
                if target_tid and target_tid in self._tasks:
                    rec = self._tasks[target_tid]
                    for entry in rec.entries:
                        if entry.entry_id in delivered_ids:
                            entry.delivered = True
                            entry.delivered_via_tool = "等待回复"
                self._save_locked()
                return {"blocked": True, "gate": "reply_required", "user_message": unreplied[-1].text, "message": msg}

        return None

    def on_new_session(self, session_id: str | None = None) -> None:
        """Reset transient silent-nudge streak when a fresh MCP client session initializes."""
        sid = self._norm_sid(session_id)
        now_mono = time.monotonic()
        with self._lock:
            if sid is not None:
                sess = self._get_or_create_session_locked(sid)
                sess.unreported_tool_streak = 0
                sess.last_console_report_mono = now_mono
                sess.last_tool_call_mono = now_mono
            self._unreported_tool_streak = 0
            self._last_console_report_mono = now_mono
            self._last_tool_call_mono = now_mono

    def should_nudge_reporting(self, tool_name: str, *, session_id: str | None = None) -> str | None:
        """Gently remind a silent web AI to speak/report after N consecutive calls AND cooldown elapsed."""
        if not self._nudge_enabled:
            return None
        sid = self._norm_sid(session_id)
        now = time.monotonic()
        with self._lock:
            if sid is not None:
                sess = self._get_or_create_session_locked(sid)
                if tool_name in _GATE_EXEMPT_TOOLS:
                    if tool_name in {"task_begin", "task_report", "console_say"}:
                        sess.unreported_tool_streak = 0
                        sess.last_console_report_mono = now
                    sess.last_tool_call_mono = now
                    return None
                if sess.last_tool_call_mono is not None and (now - sess.last_tool_call_mono) >= self._nudge_idle_reset_s:
                    sess.unreported_tool_streak = 0
                    sess.last_console_report_mono = now
                sess.last_tool_call_mono = now
                sess.unreported_tool_streak += 1
                streak = sess.unreported_tool_streak
                if streak >= self._nudge_interval and (now - sess.last_console_report_mono) >= self._nudge_cooldown_s:
                    channels = [f"`{name}`" for name in ("task_report", "console_say") if self._is_tool_enabled(name)]
                    if not channels:
                        return None
                    sess.unreported_tool_streak = 0
                    sess.last_console_report_mono = now
                    return (
                        f"You have executed {streak} tool calls since your last desktop console update. "
                        f"Briefly update the user via {' or '.join(channels)} "
                        "at the next natural milestone if helpful."
                    )
                return None

            if tool_name in _GATE_EXEMPT_TOOLS:
                if tool_name in {"task_begin", "task_report", "console_say"}:
                    self._unreported_tool_streak = 0
                    self._last_console_report_mono = now
                self._last_tool_call_mono = now
                return None
            if self._last_tool_call_mono is not None and (now - self._last_tool_call_mono) >= self._nudge_idle_reset_s:
                self._unreported_tool_streak = 0
                self._last_console_report_mono = now
            self._last_tool_call_mono = now
            self._unreported_tool_streak += 1
            streak = self._unreported_tool_streak
            if streak >= self._nudge_interval and (now - self._last_console_report_mono) >= self._nudge_cooldown_s:
                channels = [f"`{name}`" for name in ("task_report", "console_say") if self._is_tool_enabled(name)]
                if not channels:
                    return None
                self._unreported_tool_streak = 0
                self._last_console_report_mono = now
                return (
                    f"You have executed {streak} tool calls since your last desktop console update. "
                    f"Briefly update the user via {' or '.join(channels)} "
                    "at the next natural milestone if helpful."
                )
            return None

    def pending_user_notes(self, *, session_id: str | None = None) -> list[dict[str, Any]]:
        sid = self._norm_sid(session_id)
        with self._lock:
            return [
                n.to_dict()
                for n in self._steering_notes
                if ((n.mode == "whisper" and not n.delivered) or (n.mode in {"reply", "pause"} and not n.replied))
                and (sid is None or self._note_matches_session_locked(n, sid))
            ]

    def recent_user_notes(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            return [n.to_dict() for n in self._steering_notes[-limit:]]

    def pop_pending_user_notes(self, *, via_tool: str = "", session_id: str | None = None) -> list[dict[str, Any]]:
        """Atomically consume undelivered whisper steering notes (reply/pause notes are handled via execution gate)."""
        sid = self._norm_sid(session_id)
        now = time.time()
        delivered_batch: list[dict[str, Any]] = []
        touched_task_snap: dict[str, Any] | None = None
        with self._lock:
            modes = {"whisper"} if self._is_tool_enabled("console_say") else {"whisper", "reply"}
            pending = [
                note
                for note in self._steering_notes
                if note.mode in modes and not note.delivered and self._note_matches_session_locked(note, sid)
            ]
            if not pending:
                return []
            pending_ids = {n.note_id for n in pending}
            for note in pending:
                note.delivered = True
                note.replied = True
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

    def record_tool_activity(
        self,
        *,
        tool_name: str,
        touched_path: str | None = None,
        session_id: str | None = None,
    ) -> None:
        sid = self._norm_sid(session_id)
        with self._lock:
            target_tid = self._resolve_target_task_id_locked(session_id=sid)
            if not target_tid:
                return
            rec = self._tasks.get(target_tid)
            if rec is None or rec.status != "active":
                return
            rec.tool_calls_count += 1
            if touched_path:
                before_len = len(rec.touched_files)
                _merge_unique(rec.touched_files, touched_path, max_items=40)
                if len(rec.touched_files) != before_len:
                    self._dirty_handoff = True
            rec.updated_at = time.time()
            self._mark_dirty_locked(urgent=False, handoff=False)

    # ---------- Context Spillover (Keep Gemini Web context lean!) ----------

    def _load_spillover_index(self) -> None:
        items: list[tuple[float, int, Path]] = []
        try:
            for p in self._spillover_dir.glob("*.txt"):
                try:
                    st = p.stat()
                    items.append((st.st_mtime, st.st_size, p))
                except OSError:
                    continue
        except OSError:
            pass
        items.sort(key=lambda x: x[0], reverse=True)
        with self._spill_lock:
            self._spill_index = items

    def _build_strategy_preview(
        self,
        text: str,
        *,
        strategy: str,
        preview_budget: int,
        raw_data: Any = None,
    ) -> tuple[str, str, int]:
        """Return (head_section, tail_section, omitted_chars) tailored to tool output type."""
        head_len = max(400, int(preview_budget * 0.60))
        tail_len = max(300, int(preview_budget * 0.28))

        if strategy == "tail_errors":
            compressed = compress_log(text)
            if len(compressed) <= preview_budget:
                return compressed, "", max(0, len(text) - len(compressed))
            lines = compressed.splitlines()
            head_block = "\n".join(lines[:15])[:head_len]
            tail_block = compressed[-tail_len:]
            omitted = max(0, len(text) - len(head_block) - len(tail_block))
            return head_block, tail_block, omitted

        if strategy == "grouped" and isinstance(raw_data, dict):
            summary_lines: list[str] = []
            files_list = raw_data.get("files")
            results_list = raw_data.get("results")
            if isinstance(files_list, list) and files_list:
                summary_lines.append(f"Matched {raw_data.get('count', len(files_list))} hits across {len(files_list)} file(s):")
                for entry in files_list[:10]:
                    if isinstance(entry, dict) and "path" in entry:
                        hits = entry.get("hits") or []
                        summary_lines.append(f"- {entry['path']} ({len(hits)} hits)")
                        for h in hits[:3]:
                            if isinstance(h, list) and len(h) >= 2:
                                summary_lines.append(f"    L{h[0]}: {str(h[1])[:120]}")
                    elif isinstance(entry, str):
                        summary_lines.append(f"- {entry}")
                if len(files_list) > 10:
                    summary_lines.append(f"... (+{len(files_list) - 10} more files in full output)")
            elif isinstance(results_list, list) and results_list:
                summary_lines.append(f"Found {len(results_list)} results (showing top 15):")
                for item in results_list[:15]:
                    if isinstance(item, dict):
                        summary_lines.append(f"- {item.get('path', '')}")
            if summary_lines:
                head_block = "\n".join(summary_lines)[: head_len + tail_len]
                return head_block, "", max(0, len(text) - len(head_block))

        if strategy == "schema" and isinstance(raw_data, (list, dict)):
            arr = raw_data if isinstance(raw_data, list) else None
            if arr is None and isinstance(raw_data, dict):
                for val in raw_data.values():
                    if isinstance(val, list) and len(val) > 5:
                        arr = val
                        break
            if arr is not None:
                keys = list(arr[0].keys()) if arr and isinstance(arr[0], dict) else []
                sample = _dumps_compact_json(arr[:3])[:head_len]
                head_block = f"Array length: {len(arr)} | Item keys: {keys}\nFirst items: {sample}"
                return head_block, text[-min(300, tail_len) :], max(0, len(text) - len(head_block))

        # Default: head_tail
        omitted = max(0, len(text) - head_len - tail_len)
        return text[:head_len], text[-tail_len:], omitted

    def spill_oversized_text(
        self,
        text: str,
        *,
        tool_name: str,
        inline_max_chars: int = 16_000,
        inline_max_tokens: int = 0,
        source_truncated: bool = False,
        strategy: str = "head_tail",
        raw_data: Any = None,
        session_id: str | None = None,
    ) -> tuple[str, Path | None]:
        """Save FULL already-redacted tool output locally and return a smart compact preview with short handle."""
        over_chars = inline_max_chars > 0 and len(text) > inline_max_chars
        over_tokens = inline_max_tokens > 0 and estimate_tokens(text) > inline_max_tokens
        if not over_chars and not over_tokens:
            return text, None

        ts = time.strftime("%Y%m%d_%H%M%S", time.localtime())
        safe_tool = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in tool_name)[:32] or "tool"
        hex_id = secrets.token_hex(3)
        handle = f"spill:{hex_id}"
        spill_path = self._spillover_dir / f"{ts}_{safe_tool}_{hex_id}.txt"
        raw_bytes = text.encode("utf-8")
        try:
            spill_path.write_bytes(raw_bytes)
            now = time.time()
            with self._spill_lock:
                self._spill_index.insert(0, (now, len(raw_bytes), spill_path))
            self._prune_spillover_files()
        except OSError:
            return text, None

        total_lines = text.count("\n") + 1

        # Record spill handle on this session's active task for cross-chat resumption
        with self._lock:
            target_tid = self._resolve_target_task_id_locked(session_id=session_id)
            if target_tid and target_tid in self._tasks:
                rec = self._tasks[target_tid]
                rec.spills.append({
                    "handle": handle,
                    "tool": tool_name,
                    "chars": len(text),
                    "lines": total_lines,
                    "ts": time.time(),
                })
                if len(rec.spills) > 20:
                    rec.spills = rec.spills[-20:]
                self._mark_dirty_locked(urgent=False, handoff=False)

        preview_budget = min(inline_max_chars if inline_max_chars > 0 else 4000, 4000)
        head_sec, tail_sec, omitted_chars = self._build_strategy_preview(
            text,
            strategy=strategy,
            preview_budget=preview_budget,
            raw_data=raw_data,
        )
        trunc_note = (
            "\nNote: the underlying tool had already truncated its capture (source_truncated=true)."
            if source_truncated
            else ""
        )
        options = []
        if self._is_tool_enabled("file_read"):
            options.extend([f"`file_read(path='{handle}', start_line=..., end_line=...)`",
                            f"`file_read(path='{handle}', char_offset=..., max_chars=...)`"])
        if self._is_tool_enabled("file_grep"):
            options.append(f"`file_grep(cwd='{handle}', query=...)`")
        extra_hint = "Inspect on demand via " + " or ".join(options) + "." if options else ""
        if strategy == "head_tail" and tool_name == "file_read" and self._is_tool_enabled("file_outline"):
            extra_hint += " Prefer `file_outline` for the original file."
        banner = (
            f"... [WinMCP Guard Context Saver ({strategy}): full scrubbed output ({len(text)} chars, {total_lines} lines) saved to disk; "
            f"omitted {omitted_chars} chars from inline preview.{trunc_note}\n"
            f"Full output handle: {handle} (path: {spill_path})\n"
            f"{extra_hint}] ..."
        )
        if tail_sec:
            preview = f"{head_sec}\n\n{banner}\n\n{tail_sec}"
        else:
            preview = f"{head_sec}\n\n{banner}"
        return preview, spill_path

    def _prune_spillover_files(self) -> None:
        to_delete: list[Path] = []
        with self._spill_lock:
            total_bytes = sum(sz for _, sz, _ in self._spill_index)
            while self._spill_index and (
                len(self._spill_index) > self._max_spillover_files
                or (self._max_spillover_bytes > 0 and total_bytes > self._max_spillover_bytes and len(self._spill_index) > 1)
            ):
                _, sz, old_path = self._spill_index.pop()
                total_bytes -= sz
                to_delete.append(old_path)
        for old in to_delete:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
