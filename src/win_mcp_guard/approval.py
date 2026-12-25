from __future__ import annotations

import asyncio
import json
import re
import shlex
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import Any, Literal

from .policy import PolicyDecision

ApprovalOutcome = Literal["allow_once", "allow_session", "allow_dir_session", "deny", "timeout"]


@dataclass(frozen=True)
class ApprovalRequest:
    request_id: str
    tool_name: str
    risk: str
    rule_id: str
    reason: str
    summary: str
    arguments_preview: str
    timeout_s: int = 60
    allow_session_option: bool = True
    grant_dir_candidate: str | None = None


@dataclass(frozen=True)
class ApprovalResult:
    outcome: ApprovalOutcome
    comment: str = ""
    decided_by: str = "desktop_ui"

    @property
    def approved(self) -> bool:
        return self.outcome in {"allow_once", "allow_session", "allow_dir_session"}


_PRIORITY_PREVIEW_KEYS = (
    "command",
    "commands",
    "patch",
    "code",
    "path",
    "paths",
    "destination_path",
    "source_path",
    "cwd",
    "python_bin",
    "url",
    "script",
    "steps",
    "actions",
    "input_text",
)


def format_arguments_preview(arguments: dict[str, Any] | None, max_chars: int = 2400) -> str:
    if not arguments:
        return "{}"
    ordered: dict[str, Any] = {}
    for k in _PRIORITY_PREVIEW_KEYS:
        if k in arguments:
            ordered[k] = arguments[k]
    for k, v in arguments.items():
        if k not in ordered:
            ordered[k] = v
    try:
        rendered = json.dumps(ordered, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        rendered = str(ordered)
    if len(rendered) > max_chars:
        rendered = rendered[:max_chars] + f"\n... (truncated, {len(rendered)} chars total)"
    return rendered


def _extract_command_grant_scope(tool_name: str, arguments: dict[str, Any] | None, decision: PolicyDecision) -> str:
    """Derive a fine-grained scope so approving e.g. `git push` never grants `reg add` or `Remove-Item -Recurse`."""
    args = arguments or {}
    cmd_text = ""
    if tool_name in {"run_shell", "job_start", "shell_start"}:
        raw_cmds = args.get("commands")
        if isinstance(raw_cmds, list) and raw_cmds:
            cmd_text = str(raw_cmds[0] or "")
        else:
            cmd_text = str(args.get("command") or "")
    elif tool_name == "shell_send":
        cmd_text = str(args.get("input_text") or "")
    elif tool_name == "run_python":
        cmd_text = str(args.get("code") or "")

    verb_tag = ""
    stripped = cmd_text.strip()
    if stripped and tool_name != "run_python":
        try:
            toks = shlex.split(stripped.splitlines()[0], posix=False)
        except ValueError:
            toks = stripped.splitlines()[0].split()
        if toks:
            head = toks[0].strip("\"'").replace("\\", "/").rsplit("/", 1)[-1].casefold()
            if head.endswith(".exe"):
                head = head[:-4]
            if head == "git" and len(toks) >= 2:
                verb_tag = f"git:{toks[1].strip('\"\'').casefold()}"
            elif head in {"reg", "net"} and len(toks) >= 2:
                verb_tag = f"{head}:{toks[1].strip('\"\'').casefold()}"
            else:
                verb_tag = head
    elif stripped and tool_name == "run_python":
        m = re.search(
            r"(?i)(shutil\.rmtree|winreg|ctypes\.windll|os\.system|os\.startfile|subprocess\.\w+)",
            stripped,
        )
        verb_tag = m.group(1).casefold() if m else "python"

    return f"{decision.reason[:120]}|{verb_tag}"


def show_tk_approval_dialog(
    req: ApprovalRequest,
    parent: Any | None = None,
    cancel_event: threading.Event | None = None,
) -> ApprovalResult:
    """Render a dark-themed always-on-top Windows HITL approval dialog using tkinter.

    When `parent` is provided, creates a modal Toplevel on the existing Tk root (safe on
    the GUI main thread). When `parent` is None, creates a standalone Tk root.
    """
    import tkinter as tk
    from tkinter import scrolledtext

    standalone = parent is None
    win = tk.Tk() if standalone else tk.Toplevel(parent)
    win.title("WinMCP Guard — 高危操作审批")
    win.configure(bg="#11161f")
    win.attributes("-topmost", True)
    win.resizable(True, True)
    win.minsize(580, 420)

    w, h = 680, 500
    sw = win.winfo_screenwidth()
    sh = win.winfo_screenheight()
    x = max(24, (sw - w) // 2)
    y = max(24, (sh - h) // 2)
    win.geometry(f"{w}x{h}+{x}+{y}")

    risk_colors = {
        "critical": "#ff4d6d",
        "high": "#ff9f1c",
        "medium": "#38bdf8",
        "low": "#34d399",
    }
    accent = risk_colors.get(req.risk, "#ff9f1c")

    decision_box: dict[str, Any] = {"outcome": "deny", "comment": "Window closed by user"}
    remaining = [max(5, int(req.timeout_s))]
    closed = [False]

    def finish(outcome: ApprovalOutcome, comment: str = "") -> None:
        if closed[0]:
            return
        closed[0] = True
        decision_box["outcome"] = outcome
        decision_box["comment"] = comment
        try:
            win.grab_release()
        except Exception:
            pass
        try:
            win.destroy()
        except Exception:
            pass

    # Top risk banner
    banner = tk.Frame(win, bg=accent, height=6)
    banner.pack(side="top", fill="x")

    header = tk.Frame(win, bg="#11161f", padx=18, pady=12)
    header.pack(side="top", fill="x")

    title_row = tk.Frame(header, bg="#11161f")
    title_row.pack(fill="x")
    tk.Label(
        title_row,
        text=f"🛡️  [{req.risk.upper()}]  {req.tool_name}",
        font=("Segoe UI", 13, "bold"),
        fg="#f8fafc",
        bg="#11161f",
    ).pack(side="left")

    timer_var = tk.StringVar(value=f"自动拒绝倒计时: {remaining[0]}s")
    timer_label = tk.Label(
        title_row,
        textvariable=timer_var,
        font=("Consolas", 10, "bold"),
        fg=accent,
        bg="#11161f",
    )
    timer_label.pack(side="right")

    tk.Label(
        header,
        text=f"触发规则: {req.rule_id}   |   原因: {req.reason}",
        font=("Segoe UI", 9),
        fg="#cbd5e1",
        bg="#11161f",
        wraplength=630,
        justify="left",
        anchor="w",
    ).pack(fill="x", pady=(6, 0))

    # CRITICAL: Pack footer buttons FIRST with side="bottom" so ScrolledText can NEVER clip them!
    footer = tk.Frame(win, bg="#161d29", padx=18, pady=14)
    footer.pack(side="bottom", fill="x")

    deny_btn = tk.Button(
        footer,
        text="❌ 拒绝 (Esc)",
        command=lambda: finish("deny", "Denied by user"),
        font=("Segoe UI", 10, "bold"),
        bg="#dc2626",
        fg="#ffffff",
        activebackground="#b91c1c",
        activeforeground="#ffffff",
        relief="flat",
        padx=18,
        pady=8,
        cursor="hand2",
    )
    deny_btn.pack(side="right", padx=(10, 0))

    allow_btn = tk.Button(
        footer,
        text="✅ 放行本次",
        command=lambda: finish("allow_once", "Approved once by user"),
        font=("Segoe UI", 10, "bold"),
        bg="#16a34a",
        fg="#ffffff",
        activebackground="#15803d",
        activeforeground="#ffffff",
        relief="flat",
        padx=20,
        pady=8,
        cursor="hand2",
    )
    allow_btn.pack(side="right", padx=(10, 0))

    if req.grant_dir_candidate and req.risk != "critical":
        short_dir = req.grant_dir_candidate
        if len(short_dir) > 34:
            short_dir = "..." + short_dir[-31:]
        dir_btn = tk.Button(
            footer,
            text=f"📂 本会话放行目录 ({short_dir})",
            command=lambda: finish("allow_dir_session", f"Hot-granted directory: {req.grant_dir_candidate}"),
            font=("Segoe UI", 9, "bold"),
            bg="#1d4ed8",
            fg="#ffffff",
            activebackground="#1e40af",
            activeforeground="#ffffff",
            relief="flat",
            padx=12,
            pady=8,
            cursor="hand2",
        )
        dir_btn.pack(side="left")
    elif req.allow_session_option and req.risk != "critical":
        session_btn = tk.Button(
            footer,
            text="⚡ 本会话放行此类",
            command=lambda: finish("allow_session", "Approved for session by user"),
            font=("Segoe UI", 9, "bold"),
            bg="#1e293b",
            fg="#93c5fd",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            padx=14,
            pady=8,
            cursor="hand2",
        )
        session_btn.pack(side="left")

    # Payload preview box packed AFTER footer so it fills remaining space cleanly
    body = tk.Frame(win, bg="#11161f", padx=18, pady=6)
    body.pack(side="top", fill="both", expand=True)

    tk.Label(
        body,
        text="请求详情（请核对路径与命令）：",
        font=("Segoe UI", 9, "bold"),
        fg="#94a3b8",
        bg="#11161f",
        anchor="w",
    ).pack(fill="x", pady=(0, 4))

    preview = scrolledtext.ScrolledText(
        body,
        wrap="word",
        height=11,
        font=("Consolas", 9),
        bg="#0b0f17",
        fg="#e2e8f0",
        insertbackground="#e2e8f0",
        relief="flat",
        borderwidth=1,
        highlightthickness=1,
        highlightbackground="#243044",
    )
    preview.pack(fill="both", expand=True)
    preview.insert("1.0", req.arguments_preview)
    preview.configure(state="disabled")

    win.protocol("WM_DELETE_WINDOW", lambda: finish("deny", "Dialog dismissed"))
    win.bind("<Escape>", lambda _e: finish("deny", "Denied via Escape"))
    # Do NOT bind window-level <Return> to allow_once (prevents focus-steal accidental approval
    # and ensures pressing Enter while Deny button is focused never approves!).
    deny_btn.bind("<Return>", lambda _e: finish("deny", "Denied via button Enter"))
    allow_btn.bind("<Return>", lambda _e: finish("allow_once", "Approved once via button Enter"))

    def tick() -> None:
        if closed[0]:
            return
        if cancel_event is not None and cancel_event.is_set():
            finish("deny", "Resolved externally")
            return
        remaining[0] -= 1
        if remaining[0] <= 0:
            finish("timeout", f"Approval timed out after {req.timeout_s}s (fail-closed)")
            return
        timer_var.set(f"自动拒绝倒计时: {remaining[0]}s")
        win.after(1000, tick)

    def poll_cancel() -> None:
        if closed[0]:
            return
        if cancel_event is not None and cancel_event.is_set():
            finish("deny", "Resolved externally")
            return
        win.after(200, poll_cancel)

    win.after(1000, tick)
    if cancel_event is not None:
        win.after(200, poll_cancel)
    try:
        win.lift()
        # Keep the dialog visible without forcibly stealing keyboard focus from active typing;
        # default widget focus stays on the safe Deny button once the user activates the dialog.
        deny_btn.focus_set()
    except Exception:
        pass

    if standalone:
        win.mainloop()
    else:
        win.grab_set()
        win.wait_window()

    return ApprovalResult(
        outcome=decision_box["outcome"],
        comment=decision_box["comment"],
        decided_by="desktop_ui",
    )


def _run_subprocess_dialog(
    req: ApprovalRequest,
    cancel_event: threading.Event | None = None,
) -> ApprovalResult:
    """Spawn a clean single-purpose tkinter process so Tk thread rules are never violated.

    Monitors `cancel_event` so resolving via Web Console or engaging Kill Switch immediately
    terminates the standalone Tk dialog instead of leaving an orphan window open.
    """
    payload = json.dumps(asdict(req), ensure_ascii=False).encode("utf-8")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-m", "win_mcp_guard.approval"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        return ApprovalResult(outcome="deny", comment=f"Failed to launch approval dialog: {exc}")

    try:
        if proc.stdin is not None:
            proc.stdin.write(payload)
            proc.stdin.flush()
            proc.stdin.close()
    except OSError:
        pass

    deadline = time.monotonic() + req.timeout_s + 10
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return ApprovalResult(outcome="deny", comment="Dialog cancelled externally", decided_by="cancelled")
        if time.monotonic() >= deadline:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            return ApprovalResult(outcome="timeout", comment="Dialog process timed out (fail-closed)")
        time.sleep(0.1)

    stdout_bytes = proc.stdout.read() if proc.stdout is not None else b""
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    if proc.returncode != 0 or not stdout_text.strip():
        return ApprovalResult(
            outcome="deny",
            comment=f"Approval dialog exited abnormally (code={proc.returncode})",
        )
    try:
        parsed = json.loads(stdout_text.strip().splitlines()[-1])
        outcome = parsed.get("outcome", "deny")
        if outcome not in {"allow_once", "allow_session", "allow_dir_session", "deny", "timeout"}:
            outcome = "deny"
        return ApprovalResult(
            outcome=outcome,
            comment=str(parsed.get("comment") or ""),
            decided_by="desktop_ui",
        )
    except json.JSONDecodeError:
        return ApprovalResult(outcome="deny", comment="Invalid JSON from approval dialog")


ApprovalHandler = Callable[[ApprovalRequest], Awaitable[ApprovalResult]]


class ApprovalManager:
    """Coordinates desktop HITL approval prompts, session grants, and pending status callbacks."""

    def __init__(
        self,
        *,
        timeout_s: int = 60,
        handler: ApprovalHandler | None = None,
        on_pending_change: Callable[[int], None] | None = None,
    ):
        self._timeout_s = max(5, timeout_s)
        self._handler = handler
        self._on_pending_change = on_pending_change
        self._pending_listeners: list[Callable[[int], None]] = []
        self._session_grants: set[tuple[str, ...]] = set()
        self._lock = threading.RLock()
        self._pending_count = 0
        self._seq = 0
        self._pending_entries: dict[str, dict[str, Any]] = {}
        self._pending_cancel_events: dict[str, threading.Event] = {}

    def set_handler(self, handler: ApprovalHandler | None) -> None:
        with self._lock:
            self._handler = handler

    def set_pending_listener(self, listener: Callable[[int], None] | None) -> None:
        with self._lock:
            self._on_pending_change = listener

    def add_pending_listener(self, listener: Callable[[int], None]) -> None:
        with self._lock:
            if listener not in self._pending_listeners:
                self._pending_listeners.append(listener)

    def remove_pending_listener(self, listener: Callable[[int], None]) -> None:
        with self._lock:
            if listener in self._pending_listeners:
                self._pending_listeners.remove(listener)

    def clear_session_grants(self) -> None:
        with self._lock:
            self._session_grants.clear()

    @property
    def pending_count(self) -> int:
        with self._lock:
            return self._pending_count

    def list_pending(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            out: list[dict[str, Any]] = []
            for entry in self._pending_entries.values():
                req: ApprovalRequest = entry["request"]
                deadline = float(entry["deadline"])
                out.append({
                    "request_id": req.request_id,
                    "tool_name": req.tool_name,
                    "risk": req.risk,
                    "rule_id": req.rule_id,
                    "reason": req.reason,
                    "summary": req.summary,
                    "arguments_preview": req.arguments_preview,
                    "timeout_s": req.timeout_s,
                    "remaining_s": max(0, int(round(deadline - now))),
                    "allow_session_option": req.allow_session_option,
                    "grant_dir_candidate": req.grant_dir_candidate,
                })
            return out

    def get_cancel_event(self, request_id: str) -> threading.Event | None:
        with self._lock:
            return self._pending_cancel_events.get(request_id)

    def cancel_all_pending(self, reason: str = "Cancelled by Kill Switch") -> int:
        """Immediately deny and cancel every in-flight approval request (used by Kill Switch)."""
        with self._lock:
            items = list(self._pending_entries.items())
            cancel_evs = list(self._pending_cancel_events.values())
        for ev in cancel_evs:
            ev.set()
        cancelled = 0
        for _req_id, entry in items:
            loop: asyncio.AbstractEventLoop = entry["loop"]
            fut: asyncio.Future[ApprovalResult] = entry["external_future"]
            res = ApprovalResult(outcome="deny", comment=reason, decided_by="kill_switch")

            def _finish(f: asyncio.Future[ApprovalResult] = fut, r: ApprovalResult = res) -> None:
                if not f.done():
                    f.set_result(r)

            try:
                loop.call_soon_threadsafe(_finish)
                cancelled += 1
            except RuntimeError:
                pass
        return cancelled

    def resolve_pending(
        self,
        request_id: str,
        outcome: ApprovalOutcome,
        *,
        comment: str = "",
        decided_by: str = "web_console",
    ) -> bool:
        """Resolve an active pending approval from the local web console (closes any mirrored Tk popup)."""
        with self._lock:
            entry = self._pending_entries.get(request_id)
            cancel_ev = self._pending_cancel_events.get(request_id)
        if entry is None:
            return False
        if cancel_ev is not None:
            cancel_ev.set()
        loop: asyncio.AbstractEventLoop = entry["loop"]
        fut: asyncio.Future[ApprovalResult] = entry["external_future"]
        res = ApprovalResult(outcome=outcome, comment=comment, decided_by=decided_by)

        def _finish() -> None:
            if not fut.done():
                fut.set_result(res)

        try:
            loop.call_soon_threadsafe(_finish)
            return True
        except RuntimeError:
            return False

    def _bump_pending(self, delta: int) -> None:
        with self._lock:
            self._pending_count = max(0, self._pending_count + delta)
            count = self._pending_count
            cb = self._on_pending_change
            listeners = list(self._pending_listeners)
        if cb is not None:
            try:
                cb(count)
            except Exception:
                pass
        for listener in listeners:
            try:
                listener(count)
            except Exception:
                pass

    @staticmethod
    def _build_session_grant_key(
        tool_name: str,
        decision: PolicyDecision,
        arguments: dict[str, Any] | None,
    ) -> tuple[str, ...]:
        if decision.rule_id in {
            "high_risk_command_approval",
            "turbo_system_command_approval",
            "turbo_python_system_approval",
            "python_side_effect_approval",
        }:
            return (
                tool_name,
                decision.rule_id,
                _extract_command_grant_scope(tool_name, arguments, decision),
            )
        return (tool_name, decision.rule_id)

    async def request_approval(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None,
        decision: PolicyDecision,
        grant_dir_candidate: str | None = None,
    ) -> ApprovalResult:
        grant_key = self._build_session_grant_key(tool_name, decision, arguments)
        if decision.risk != "critical":
            with self._lock:
                if grant_key in self._session_grants:
                    return ApprovalResult(
                        outcome="allow_session",
                        comment="Matched active session grant",
                        decided_by="session_grant",
                    )

        with self._lock:
            self._seq += 1
            req_id = f"apr-{int(time.time())}-{self._seq}"
            custom_handler = self._handler

        req = ApprovalRequest(
            request_id=req_id,
            tool_name=tool_name,
            risk=decision.risk,
            rule_id=decision.rule_id,
            reason=decision.reason,
            summary=decision.summary,
            arguments_preview=format_arguments_preview(arguments),
            timeout_s=self._timeout_s,
            allow_session_option=(decision.risk != "critical"),
            grant_dir_candidate=grant_dir_candidate,
        )

        loop = asyncio.get_running_loop()
        external_fut: asyncio.Future[ApprovalResult] = loop.create_future()
        cancel_ev = threading.Event()
        with self._lock:
            self._pending_entries[req_id] = {
                "request": req,
                "deadline": time.time() + self._timeout_s,
                "loop": loop,
                "external_future": external_fut,
            }
            self._pending_cancel_events[req_id] = cancel_ev

        self._bump_pending(1)
        try:
            if custom_handler is not None:
                handler_task = asyncio.create_task(custom_handler(req))
            else:
                handler_task = asyncio.create_task(asyncio.to_thread(_run_subprocess_dialog, req, cancel_ev))

            done, pending = await asyncio.wait(
                {handler_task, external_fut},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if external_fut in done and not external_fut.cancelled():
                cancel_ev.set()
                result = external_fut.result()
                for p in pending:
                    p.cancel()
            else:
                result = handler_task.result()
                if not external_fut.done():
                    external_fut.cancel()
        finally:
            cancel_ev.set()
            with self._lock:
                self._pending_entries.pop(req_id, None)
                self._pending_cancel_events.pop(req_id, None)
            self._bump_pending(-1)

        if result.outcome == "allow_session" and decision.risk != "critical":
            with self._lock:
                self._session_grants.add(grant_key)
        return result


def _cli_dialog_entry() -> None:
    raw = sys.stdin.read()
    data = json.loads(raw)
    req = ApprovalRequest(**data)
    res = show_tk_approval_dialog(req, parent=None)
    print(json.dumps(asdict(res), ensure_ascii=False), flush=True)


if __name__ == "__main__":
    _cli_dialog_entry()
