from __future__ import annotations

import asyncio
import concurrent.futures
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext
from typing import Any

import pystray
import uvicorn
from PIL import Image, ImageDraw

from . import __version__
from .approval import ApprovalRequest, ApprovalResult, show_tk_approval_dialog
from .brand_icon import render_tray_star_icon
from .config import GuardConfig, PolicyMode
from .event_bus import GuardEvent
from .mcp_server import create_guard_app
from .proxy import GuardRuntime
from .supervisor import ProcessSupervisor
from .updater import spawn_relaunch_helper


def _make_shield_icon(color_hex: str, ring_hex: str = "#0f172a") -> Image.Image:
    """Draw a crisp 64x64 shield icon for the Windows system tray."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    shield = [
        (32, 4),
        (56, 13),
        (54, 34),
        (44, 50),
        (32, 60),
        (20, 50),
        (10, 34),
        (8, 13),
    ]
    draw.polygon(shield, fill=color_hex, outline=ring_hex)
    inner = [
        (32, 13),
        (47, 19),
        (45, 33),
        (32, 49),
        (19, 33),
        (17, 19),
    ]
    draw.polygon(inner, outline="#ffffff")
    return img


_ICONS: dict[str, Image.Image] = {}


def _get_status_icon(state: str) -> Image.Image:
    if not _ICONS:
        _ICONS["ok"] = render_tray_star_icon("ok")
        _ICONS["readonly"] = render_tray_star_icon("readonly")
        _ICONS["pending"] = render_tray_star_icon("pending")
        _ICONS["killed"] = render_tray_star_icon("killed")
    return _ICONS.get(state, _ICONS["ok"])


class GuardTrayApplication:
    """Unified Windows System Tray + Live Monitor Console + Shared-Thread HITL Approval Host."""

    def __init__(self, config: GuardConfig):
        self.config = config
        self.runtime = GuardRuntime(config)
        self.supervisor = ProcessSupervisor(self.runtime)
        self.app = create_guard_app(
            self.runtime,
            get_public_mcp_url=self._current_mcp_url,
            on_kill_switch_toggle=self._handle_console_kill_toggle,
            on_pick_directory=self._pick_directory_from_console,
            on_reconnect_tunnel=(self._reconnect_tunnel_from_console if self.supervisor.manages_tunnel else None),
            on_restart_for_update=self._restart_for_update,
            on_app_shutdown=self.shutdown,
        )

        self._root: tk.Tk | None = None
        self._monitor_win: tk.Toplevel | None = None
        self._log_widget: scrolledtext.ScrolledText | None = None
        self._status_var: tk.StringVar | None = None
        self._mode_var: tk.StringVar | None = None
        self._endpoint_var: tk.StringVar | None = None
        self._kill_btn: tk.Button | None = None
        self._mode_buttons: dict[PolicyMode, tuple[tk.Button, str]] = {}
        self._stats_var: tk.StringVar | None = None

        self._tray_icon: pystray.Icon | None = None
        self._uvicorn_server: uvicorn.Server | None = None
        self._server_thread: threading.Thread | None = None
        self._console_proc: subprocess.Popen[Any] | None = None
        self._minimized = False
        self._shutting_down = False
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = threading.Event()

        self._counts = {"allow": 0, "approved": 0, "denied": 0, "redacted": 0}

    def _current_mcp_url(self) -> str:
        pub = self.supervisor.active_public_url
        if not pub:
            oauth = getattr(self.runtime, "oauth", None)
            if oauth is not None:
                pub = oauth.public_base_url()
        if not pub:
            pub = f"http://{self.config.server.listen_host}:{self.config.server.listen_port}"
        return pub.rstrip("/") + "/mcp"

    def _compute_visual_state(self) -> str:
        if self.runtime.is_killed:
            return "killed"
        if self.runtime.approval.pending_count > 0:
            return "pending"
        if self.runtime.mode == "strict_readonly":
            return "readonly"
        return "ok"

    def _refresh_indicators(self) -> None:
        state = self._compute_visual_state()
        if self._tray_icon is not None:
            try:
                self._tray_icon.icon = _get_status_icon(state)
                title_map = {
                    "ok": f"WinMCP Guard v{__version__} — 运行中 ({self.runtime.mode})",
                    "readonly": "WinMCP Guard — 严格只读模式",
                    "pending": f"WinMCP Guard — 等待桌面审批 ({self.runtime.approval.pending_count})",
                    "killed": "WinMCP Guard — 已紧急熔断 (KILL SWITCH)",
                }
                self._tray_icon.title = title_map.get(state, "WinMCP Guard")
                self._tray_icon.update_menu()
            except Exception:
                pass
        if self._root is not None:
            try:
                self._root.after(0, self._update_monitor_header)
            except Exception:
                pass

    def _update_monitor_header(self) -> None:
        if self._monitor_win is None or not self._monitor_win.winfo_exists():
            return
        state = self._compute_visual_state()
        if self._status_var is not None:
            labels = {
                "ok": f"● {'极速守护中 (TURBO)' if self.runtime.mode == 'turbo' else f'守护运行中 ({self.config.server.mode.upper()})'}",
                "readonly": "● 严格只读防御 (STRICT READ-ONLY)",
                "pending": f"● 等待人工审批 ({self.runtime.approval.pending_count})",
                "killed": "● 已紧急熔断 (KILL SWITCH ACTIVE)",
            }
            self._status_var.set(labels.get(state, "● 运行中"))
        if self._mode_var is not None:
            mode_desc = {
                "turbo": "当前模式: ⚡ 极速 Turbo（自由开发，仅拦禁区与系统破坏）",
                "guarded_workspace": "当前模式: 🛡️ 白名单护栏（全盘只读，白名单目录可写）",
                "strict_readonly": "当前模式: 🔒 仅只读（禁止写入、删除与命令）",
                "approval_all": "当前模式: ✋ 全审批（所有非只读操作均弹窗）",
            }
            self._mode_var.set(mode_desc.get(self.runtime.mode, f"当前模式: {self.runtime.mode}"))
        for mode_key, (btn, active_bg) in list(self._mode_buttons.items()):
            try:
                if btn.winfo_exists():
                    if mode_key == self.runtime.mode:
                        btn.configure(bg=active_bg, fg="#ffffff", font=("Segoe UI", 9, "bold"))
                    else:
                        btn.configure(bg="#1f2937", fg="#94a3b8", font=("Segoe UI", 9))
            except Exception:
                pass
        if self._endpoint_var is not None:
            self._endpoint_var.set(f"MCP 接入地址: {self._current_mcp_url()}")
        if self._kill_btn is not None:
            if self.runtime.is_killed:
                self._kill_btn.configure(text="🟢 恢复守护", bg="#16a34a", activebackground="#15803d")
            else:
                self._kill_btn.configure(text="🛑 一键紧急熔断", bg="#dc2626", activebackground="#b91c1c")
        if self._stats_var is not None:
            c = self._counts
            self._stats_var.set(
                f"本机监听 {self.config.server.listen_host}:{self.config.server.listen_port}   |   "
                f"放行: {c['allow']}  弹窗批准: {c['approved']}  拦截/拒绝: {c['denied']}  脱敏: {c['redacted']}"
            )

    def _on_event(self, event: GuardEvent) -> None:
        if event.outcome == "allow":
            self._counts["allow"] += 1
        elif event.outcome == "approved":
            self._counts["approved"] += 1
        elif event.outcome in {"denied", "deny", "timeout"}:
            self._counts["denied"] += 1
        elif event.outcome == "redacted":
            self._counts["redacted"] += 1

        if self._root is not None:
            try:
                self._root.after(0, lambda ev=event: self._append_log_line(ev))
            except Exception:
                pass

    def _append_log_line(self, event: GuardEvent) -> None:
        self._update_monitor_header()
        if self._log_widget is None or not self._log_widget.winfo_exists():
            return
        tag = event.outcome if event.outcome in {
            "allow", "approved", "denied", "deny", "timeout", "pending", "redacted", "error", "info"
        } else "info"
        self._log_widget.configure(state="normal")
        self._log_widget.insert("end", event.format_line() + "\n", tag)
        self._log_widget.see("end")
        self._log_widget.configure(state="disabled")

    def _copy_to_clipboard(self, text: str, label: str) -> None:
        if self._root is None:
            return
        try:
            self._root.clipboard_clear()
            self._root.clipboard_append(text)
            self._root.update()
            self.runtime.event_bus.emit(
                kind="system",
                tool="tray",
                outcome="info",
                risk="low",
                summary=f"已复制到剪贴板: {label}",
            )
        except Exception:
            pass

    async def _tk_approval_handler(self, req: ApprovalRequest) -> ApprovalResult:
        if self._root is None:
            return ApprovalResult(outcome="deny", comment="GUI root unavailable")

        fut: concurrent.futures.Future[ApprovalResult] = concurrent.futures.Future()
        cancel_ev = self.runtime.approval.get_cancel_event(req.request_id)

        def _open_on_gui_thread() -> None:
            try:
                res = show_tk_approval_dialog(req, parent=self._root, cancel_event=cancel_ev)
                if not fut.done():
                    fut.set_result(res)
            except Exception as exc:
                if not fut.done():
                    fut.set_result(ApprovalResult(outcome="deny", comment=f"UI error: {exc}"))

        self._root.after(0, _open_on_gui_thread)
        return await asyncio.wrap_future(fut)

    def _console_launch_url(self) -> str:
        host = self.config.server.listen_host
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        # Use a short-lived one-time exchange code so the long-lived local_ui_token
        # never appears in msedge.exe / chrome.exe process command lines.
        code = self.runtime.issue_console_exchange_code(ttl_s=20.0)
        return f"http://{host}:{self.config.server.listen_port}/ui?code={code}"

    def _wait_for_local_server(self, timeout_s: float = 4.0) -> bool:
        host = self.config.server.listen_host
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        port = self.config.server.listen_port
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, port), timeout=0.25):
                    return True
            except OSError:
                time.sleep(0.1)
        return False

    def _find_chromium_app_exe(self) -> str | None:
        candidates = [
            shutil.which("msedge"),
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            shutil.which("chrome"),
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ]
        for raw in candidates:
            if raw and Path(raw).is_file():
                return str(raw)
        return None

    def _open_web_console(self) -> None:
        """Open the Gemini-Desktop-styled local console in a clean frameless Edge/Chrome app window."""
        if not self.config.server.console_enabled:
            if self._root is not None:
                self._root.after(0, self._open_monitor_window)
            return

        def _worker() -> None:
            self._wait_for_local_server(timeout_s=4.0)
            url = self._console_launch_url()
            exe = self._find_chromium_app_exe()
            if exe:
                profile_dir = self.config.resolve_local_path("state/console_profile")
                profile_dir.mkdir(parents=True, exist_ok=True)
                try:
                    self._console_proc = subprocess.Popen(
                        [
                            exe,
                            f"--app={url}",
                            f"--user-data-dir={profile_dir}",
                            "--window-size=1180,780",
                            "--no-first-run",
                            "--no-default-browser-check",
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return
                except OSError:
                    pass
            try:
                webbrowser.open(url)
            except Exception:
                if self._root is not None:
                    self._root.after(0, self._open_monitor_window)

        threading.Thread(target=_worker, name="win-mcp-guard-ui-launch", daemon=True).start()

    def _handle_console_kill_toggle(self, engage: bool, reason: str) -> None:
        if engage:
            self.supervisor.emergency_kill(reason)
        else:
            self.supervisor.resume_after_kill()

    def _reconnect_tunnel_from_console(self) -> dict[str, Any]:
        return self.supervisor.reconnect_tunnel(reason="用户在桌面控制台点击重连隧道")

    def _pick_directory_from_console(self) -> str | None:
        if self._root is None:
            return None
        fut: concurrent.futures.Future[str | None] = concurrent.futures.Future()

        def _pick_on_gui_thread() -> None:
            try:
                chosen = filedialog.askdirectory(parent=self._root, title="选择要临时放行写入的文件夹")
                if not fut.done():
                    fut.set_result(chosen or None)
            except Exception:
                if not fut.done():
                    fut.set_result(None)

        self._root.after(0, _pick_on_gui_thread)
        try:
            return fut.result(timeout=120)
        except Exception:
            return None

    def _open_monitor_window(self) -> None:
        if self._root is None:
            return
        if self._monitor_win is not None and self._monitor_win.winfo_exists():
            self._monitor_win.deiconify()
            self._monitor_win.lift()
            self._monitor_win.focus_force()
            return

        win = tk.Toplevel(self._root)
        win.title(f"WinMCP Guard v{__version__} — 实时监控台")
        win.configure(bg="#0d1117")
        win.geometry("920x580")
        win.minsize(740, 440)
        self._monitor_win = win

        top = tk.Frame(win, bg="#161b22", padx=14, pady=10)
        top.pack(fill="x")

        self._status_var = tk.StringVar(value="● 守护运行中")
        tk.Label(
            top,
            textvariable=self._status_var,
            font=("Segoe UI", 11, "bold"),
            fg="#34d399",
            bg="#161b22",
        ).pack(side="left")

        self._kill_btn = tk.Button(
            top,
            text="🛑 一键紧急熔断",
            command=self._toggle_kill_switch_ui,
            font=("Segoe UI", 10, "bold"),
            bg="#dc2626",
            fg="#ffffff",
            relief="flat",
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self._kill_btn.pack(side="right")

        # Endpoint & quick copy strip
        ep_bar = tk.Frame(win, bg="#111827", padx=14, pady=7)
        ep_bar.pack(fill="x")

        self._endpoint_var = tk.StringVar(value=f"MCP 接入地址: {self._current_mcp_url()}")
        tk.Label(
            ep_bar,
            textvariable=self._endpoint_var,
            font=("Consolas", 9),
            fg="#38bdf8",
            bg="#111827",
        ).pack(side="left")

        tk.Button(
            ep_bar,
            text="复制 MCP 地址",
            command=lambda: self._copy_to_clipboard(self._current_mcp_url(), "MCP URL"),
            font=("Segoe UI", 8, "bold"),
            bg="#1e293b",
            fg="#e2e8f0",
            relief="flat",
            padx=10,
            pady=3,
            cursor="hand2",
        ).pack(side="right", padx=(6, 0))

        oauth = getattr(self.runtime, "oauth", None)
        if oauth is not None:
            tk.Button(
                ep_bar,
                text="复制 OAuth PIN",
                command=lambda: self._copy_to_clipboard(oauth.admin_pin, "OAuth Admin PIN (切勿发给外人)"),
                font=("Segoe UI", 8, "bold"),
                bg="#1e293b",
                fg="#fbbf24",
                relief="flat",
                padx=10,
                pady=3,
                cursor="hand2",
            ).pack(side="right", padx=(6, 0))

        # Mode switch toolbar
        bar = tk.Frame(win, bg="#0d1117", padx=14, pady=8)
        bar.pack(fill="x")

        self._mode_var = tk.StringVar(value="")
        tk.Label(
            bar,
            textvariable=self._mode_var,
            font=("Segoe UI", 9, "bold"),
            fg="#e2e8f0",
            bg="#0d1117",
            anchor="w",
        ).pack(side="top", fill="x", pady=(0, 6))

        btn_row = tk.Frame(bar, bg="#0d1117")
        btn_row.pack(fill="x")

        self._mode_buttons.clear()

        def make_mode_btn(label: str, mode: PolicyMode, active_bg: str) -> tk.Button:
            b = tk.Button(
                btn_row,
                text=label,
                command=lambda m=mode: self.runtime.set_mode(m),
                font=("Segoe UI", 9),
                bg="#1f2937",
                fg="#94a3b8",
                activebackground=active_bg,
                activeforeground="#ffffff",
                relief="flat",
                padx=12,
                pady=5,
                cursor="hand2",
            )
            self._mode_buttons[mode] = (b, active_bg)
            return b

        make_mode_btn("⚡ 极速 Turbo", "turbo", "#059669").pack(side="left", padx=(0, 8))
        make_mode_btn("🛡️ 白名单护栏", "guarded_workspace", "#2563eb").pack(side="left", padx=(0, 8))
        make_mode_btn("🔒 仅只读", "strict_readonly", "#0891b2").pack(side="left", padx=(0, 8))
        make_mode_btn("✋ 全审批", "approval_all", "#d97706").pack(side="left", padx=(0, 8))

        tk.Button(
            btn_row,
            text="测试审批弹窗",
            command=self._trigger_test_dialog,
            font=("Segoe UI", 9),
            bg="#1e293b",
            fg="#fbbf24",
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side="right")

        tk.Button(
            btn_row,
            text="📂 目录权限",
            command=self._open_directories_dialog,
            font=("Segoe UI", 9),
            bg="#1e293b",
            fg="#93c5fd",
            relief="flat",
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        # Log stream
        log_frame = tk.Frame(win, bg="#0d1117", padx=14, pady=4)
        log_frame.pack(fill="both", expand=True)

        log_box = scrolledtext.ScrolledText(
            log_frame,
            wrap="word",
            font=("Consolas", 9),
            bg="#090d13",
            fg="#e2e8f0",
            relief="flat",
            highlightthickness=1,
            highlightbackground="#1f2937",
        )
        log_box.pack(fill="both", expand=True)
        log_box.tag_config("allow", foreground="#34d399")
        log_box.tag_config("approved", foreground="#38bdf8")
        log_box.tag_config("pending", foreground="#fbbf24")
        log_box.tag_config("redacted", foreground="#c084fc")
        log_box.tag_config("denied", foreground="#f87171")
        log_box.tag_config("deny", foreground="#f87171")
        log_box.tag_config("timeout", foreground="#fb923c")
        log_box.tag_config("error", foreground="#f43f5e")
        log_box.tag_config("info", foreground="#94a3b8")

        for ev in self.runtime.event_bus.recent(150):
            tag = ev.outcome if ev.outcome in {
                "allow", "approved", "denied", "deny", "timeout", "pending", "redacted", "error", "info"
            } else "info"
            log_box.insert("end", ev.format_line() + "\n", tag)
        log_box.see("end")
        log_box.configure(state="disabled")
        self._log_widget = log_box

        # Footer stats
        footer = tk.Frame(win, bg="#161b22", padx=14, pady=7)
        footer.pack(fill="x")
        self._stats_var = tk.StringVar(value="")
        tk.Label(
            footer,
            textvariable=self._stats_var,
            font=("Consolas", 8),
            fg="#94a3b8",
            bg="#161b22",
            anchor="w",
        ).pack(fill="x")

        win.protocol("WM_DELETE_WINDOW", win.withdraw)
        self._update_monitor_header()
        # Bring cleanly to foreground on Windows even when parent Tk root is withdrawn
        try:
            win.deiconify()
            win.attributes("-topmost", True)
            win.lift()
            win.focus_force()
            win.after(400, lambda: win.winfo_exists() and win.attributes("-topmost", False))
        except Exception:
            pass

    def _toggle_kill_switch_ui(self) -> None:
        if self.runtime.is_killed:
            threading.Thread(target=self.supervisor.resume_after_kill, daemon=True).start()
        else:
            threading.Thread(
                target=self.supervisor.emergency_kill,
                args=("Kill Switch clicked by user",),
                daemon=True,
            ).start()

    def _open_directories_dialog(self) -> None:
        if self._root is None:
            return
        dlg = tk.Toplevel(self._root)
        dlg.title("WinMCP Guard — 可写目录热授权管理")
        dlg.configure(bg="#0d1117")
        dlg.geometry("620x420")
        dlg.minsize(520, 340)
        dlg.attributes("-topmost", True)

        footer = tk.Frame(dlg, bg="#161b22", padx=14, pady=10)
        footer.pack(side="bottom", fill="x")

        body = tk.Frame(dlg, bg="#0d1117", padx=14, pady=12)
        body.pack(side="top", fill="both", expand=True)

        tk.Label(
            body,
            text="永久白名单目录（来自 config.local.yaml）：",
            font=("Segoe UI", 9, "bold"),
            fg="#94a3b8",
            bg="#0d1117",
            anchor="w",
        ).pack(fill="x")

        perm_text = "\n".join(f"• {p}" for p in self.runtime.policy.writable_roots) or "(无)"
        tk.Label(
            body,
            text=perm_text,
            font=("Consolas", 9),
            fg="#cbd5e1",
            bg="#111827",
            justify="left",
            anchor="w",
            padx=10,
            pady=8,
        ).pack(fill="x", pady=(4, 12))

        tk.Label(
            body,
            text="本会话临时放行目录（实时生效，无需重启，退出后自动清空）：",
            font=("Segoe UI", 9, "bold"),
            fg="#38bdf8",
            bg="#0d1117",
            anchor="w",
        ).pack(fill="x")

        lb = tk.Listbox(
            body,
            font=("Consolas", 9),
            bg="#090d13",
            fg="#e2e8f0",
            selectbackground="#1d4ed8",
            relief="flat",
            highlightthickness=1,
            highlightbackground="#1f2937",
        )
        lb.pack(fill="both", expand=True, pady=(4, 0))

        def refresh_list() -> None:
            lb.delete(0, "end")
            for p in self.runtime.policy.session_writable_roots:
                lb.insert("end", str(p))

        def add_dir() -> None:
            dlg.attributes("-topmost", False)
            chosen = filedialog.askdirectory(parent=dlg, title="选择要临时放行写入的文件夹")
            dlg.attributes("-topmost", True)
            if not chosen:
                return
            try:
                added = self.runtime.policy.add_session_writable_root(chosen)
                self.runtime.event_bus.emit(
                    kind="system",
                    tool="policy",
                    outcome="approved",
                    risk="low",
                    summary=f"热授权本会话可写目录: {added}",
                )
                refresh_list()
            except PermissionError as exc:
                messagebox.showerror("拒绝授权", str(exc), parent=dlg)

        def remove_selected() -> None:
            sel = lb.curselection()
            if not sel:
                return
            path_str = lb.get(sel[0])
            if self.runtime.policy.remove_session_writable_root(path_str):
                self.runtime.event_bus.emit(
                    kind="system",
                    tool="policy",
                    outcome="info",
                    risk="low",
                    summary=f"移除临时可写目录: {path_str}",
                )
                refresh_list()

        def clear_all() -> None:
            self.runtime.policy.clear_session_writable_roots()
            self.runtime.event_bus.emit(
                kind="system",
                tool="policy",
                outcome="info",
                risk="low",
                summary="已清空全部本会话临时可写目录",
            )
            refresh_list()

        tk.Button(
            footer,
            text="+ 添加临时可写目录",
            command=add_dir,
            font=("Segoe UI", 9, "bold"),
            bg="#059669",
            fg="#ffffff",
            relief="flat",
            padx=12,
            pady=6,
            cursor="hand2",
        ).pack(side="left")

        tk.Button(
            footer,
            text="移除选中",
            command=remove_selected,
            font=("Segoe UI", 9),
            bg="#1f2937",
            fg="#f87171",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
        ).pack(side="left", padx=(8, 0))

        tk.Button(
            footer,
            text="清空全部",
            command=clear_all,
            font=("Segoe UI", 9),
            bg="#1f2937",
            fg="#94a3b8",
            relief="flat",
            padx=10,
            pady=6,
            cursor="hand2",
        ).pack(side="left", padx=(8, 0))

        tk.Button(
            footer,
            text="关闭",
            command=dlg.destroy,
            font=("Segoe UI", 9),
            bg="#334155",
            fg="#ffffff",
            relief="flat",
            padx=14,
            pady=6,
            cursor="hand2",
        ).pack(side="right")

        refresh_list()
        dlg.lift()
        dlg.focus_force()

    def _trigger_test_dialog(self) -> None:
        if self._root is None:
            return
        sample = ApprovalRequest(
            request_id="test-preview",
            tool_name="run_shell",
            risk="high",
            rule_id="high_risk_command_approval",
            reason="演示弹窗：检测到高危命令 Remove-Item（此测试不会真正执行任何命令）",
            summary="run_shell: Remove-Item -Recurse ./demo_temp",
            arguments_preview='{\n  "command": "Remove-Item -Recurse -Force ./demo_temp",\n  "cwd": "."\n}',
            timeout_s=30,
            allow_session_option=True,
        )
        res = show_tk_approval_dialog(sample, parent=self._root)
        self.runtime.event_bus.emit(
            kind="system",
            tool="test_dialog",
            outcome="info",
            risk="low",
            summary=f"弹窗演练结束: {res.outcome}",
            detail=res.comment,
        )

    def _build_tray_menu(self) -> pystray.Menu:
        def _is_mode(m: PolicyMode):
            return lambda _item: self.runtime.mode == m

        oauth = getattr(self.runtime, "oauth", None)

        return pystray.Menu(
            pystray.MenuItem(
                lambda _item: f"WinMCP Guard [{self.runtime.mode}]" + (" [已熔断]" if self.runtime.is_killed else ""),
                None,
                enabled=False,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "打开桌面控制台",
                lambda _icon, _item: self._open_web_console(),
                default=True,
            ),
            pystray.MenuItem(
                "打开经典轻量日志窗",
                lambda _icon, _item: self._root and self._root.after(0, self._open_monitor_window),
            ),
            pystray.MenuItem(
                "📂 管理临时可写目录（热授权）",
                lambda _icon, _item: self._root and self._root.after(0, self._open_directories_dialog),
            ),
            pystray.MenuItem(
                "复制 MCP 接入地址",
                lambda _i, _it: self._root and self._root.after(0, lambda: self._copy_to_clipboard(self._current_mcp_url(), "MCP URL")),
            ),
            pystray.MenuItem(
                "复制 OAuth 管理员 PIN",
                lambda _i, _it: oauth and self._root and self._root.after(0, lambda: self._copy_to_clipboard(oauth.admin_pin, "OAuth Admin PIN")),
                visible=oauth is not None,
            ),
            pystray.MenuItem(
                "切换安全模式",
                pystray.Menu(
                    pystray.MenuItem(
                        "⚡ 极速 Turbo 模式（低打扰开发推荐）",
                        lambda _i, _it: self.runtime.set_mode("turbo"),
                        checked=_is_mode("turbo"),
                        radio=True,
                    ),
                    pystray.MenuItem(
                        "护栏模式（全盘只读 + 白名单可写）",
                        lambda _i, _it: self.runtime.set_mode("guarded_workspace"),
                        checked=_is_mode("guarded_workspace"),
                        radio=True,
                    ),
                    pystray.MenuItem(
                        "严格全只读模式",
                        lambda _i, _it: self.runtime.set_mode("strict_readonly"),
                        checked=_is_mode("strict_readonly"),
                        radio=True,
                    ),
                    pystray.MenuItem(
                        "全操作弹窗审批",
                        lambda _i, _it: self.runtime.set_mode("approval_all"),
                        checked=_is_mode("approval_all"),
                        radio=True,
                    ),
                ),
            ),
            pystray.MenuItem(
                "清除本会话临时放行",
                lambda _i, _it: self.runtime.approval.clear_session_grants(),
            ),
            pystray.MenuItem(
                lambda _item: "🟢 恢复守护 (解除熔断)" if self.runtime.is_killed else "🛑 一键紧急熔断 (Kill Switch)",
                lambda _i, _it: self._toggle_kill_switch_ui(),
            ),
            pystray.MenuItem(
                "重连 Cloudflare 隧道",
                lambda _i, _it: threading.Thread(
                    target=self.supervisor.reconnect_tunnel,
                    kwargs={"reason": "用户在系统托盘点击重连隧道"},
                    daemon=True,
                ).start(),
                visible=self.supervisor.manages_tunnel,
            ),
            pystray.MenuItem(
                lambda _item: (
                    f"⬆️ 发现新版本 {self.runtime.updater.snapshot().get('latest_tag')} — 一键热更新"
                    if self.runtime.updater.snapshot().get("update_available")
                    else f"检查更新 (当前 v{__version__})"
                ),
                lambda _i, _it: self._handle_tray_update_click(),
                visible=self.runtime.updater.enabled,
            ),
            pystray.MenuItem(
                "测试桌面审批弹窗",
                lambda _i, _it: self._root and self._root.after(0, self._trigger_test_dialog),
            ),
            pystray.MenuItem(
                "关闭控制台窗口时自动停止服务",
                lambda _i, _it: self.runtime.set_exit_on_console_close(not self.runtime.exit_on_console_close),
                checked=lambda _item: self.runtime.exit_on_console_close,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "退出 WinMCP Guard（停止全部服务）",
                lambda _i, _it: self.shutdown(),
            ),
        )

    def _start_server_thread(self) -> None:
        uv_cfg = uvicorn.Config(
            self.app,
            host=self.config.server.listen_host,
            port=self.config.server.listen_port,
            log_level="warning",
            log_config=None,
            access_log=False,
        )
        self._uvicorn_server = uvicorn.Server(uv_cfg)

        def _runner() -> None:
            self._uvicorn_server.run()  # type: ignore[union-attr]

        self._server_thread = threading.Thread(target=_runner, name="win-mcp-guard-http", daemon=True)
        self._server_thread.start()

    def _destroy_tk(self) -> None:
        if self._root is None:
            return
        try:
            self._root.quit()
        except Exception:
            pass
        try:
            self._root.destroy()
        except Exception:
            pass

    def _handle_tray_update_click(self) -> None:
        snap = self.runtime.updater.snapshot()
        if snap.get("update_available"):
            threading.Thread(
                target=self.runtime.updater.apply_update,
                kwargs={
                    "on_restart": self._restart_for_update,
                    "pending_approvals": self.runtime.approval.pending_count,
                },
                name="wmg-tray-update-apply",
                daemon=True,
            ).start()
        else:
            threading.Thread(
                target=self.runtime.updater.check_for_updates,
                kwargs={"force": True, "notify": True},
                name="wmg-tray-update-check",
                daemon=True,
            ).start()

    def _restart_for_update(self, rollback_meta: dict[str, Any], _target_tag: str) -> bool:
        py_exe = sys.executable
        if sys.platform == "win32" and Path(py_exe).name.lower() == "python.exe":
            pyw = Path(py_exe).with_name("pythonw.exe")
            if pyw.is_file():
                py_exe = str(pyw)

        cmd = [py_exe, "-m", "win_mcp_guard.cli", "tray"]
        if self.config.config_path is not None:
            cmd += ["--config", str(self.config.config_path)]
        if self._minimized:
            cmd.append("--minimized")

        host = self.config.server.listen_host
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        healthz_url = f"http://{host}:{self.config.server.listen_port}/healthz"

        spawn_relaunch_helper(
            old_pid=os.getpid(),
            relaunch_cmd=cmd,
            cwd=self.runtime.updater.repo_root,
            healthz_url=healthz_url,
            rollback_meta=rollback_meta,
        )
        # Brief delay so HTTP response for /api/local/update/apply finishes cleanly before shutdown
        threading.Timer(0.35, self.shutdown).start()
        return True

    def shutdown(self, *, from_mainloop_exit: bool = False) -> None:
        with self._shutdown_lock:
            if self._shutting_down:
                if from_mainloop_exit:
                    # Normal shutdown triggered _destroy_tk() on main thread; wait cleanly
                    # for the background shutdown thread to finish flushing OAuth/tasks/audit!
                    already_running = True
                else:
                    # User explicitly clicked Quit a second time — force immediate exit so tray never hangs
                    os._exit(0)
            else:
                self._shutting_down = True
                already_running = False
        if already_running:
            self._shutdown_done.wait(timeout=4.0)
            return

        def _do_shutdown() -> None:
            try:
                self.runtime.updater.stop()
                self.runtime.tasks.flush()
                self.runtime.notify_shutdown()
                if self._tray_icon is not None:
                    try:
                        self._tray_icon.visible = False
                    except Exception:
                        pass
                    try:
                        self._tray_icon.stop()
                    except Exception:
                        pass
                # Brief pause so connected console window receives server_shutdown SSE and closes itself cleanly
                time.sleep(0.25)
                if self._console_proc is not None and self._console_proc.poll() is None:
                    try:
                        self._console_proc.terminate()
                    except Exception:
                        pass
                if self._uvicorn_server is not None:
                    self._uvicorn_server.should_exit = True
                    self._uvicorn_server.force_exit = True
                if self._server_thread is not None and self._server_thread.is_alive():
                    self._server_thread.join(timeout=1.5)
                self.supervisor.stop_all()
                toolset = getattr(self.runtime, "toolset", None)
                if toolset is not None:
                    try:
                        toolset.close()
                    except Exception:
                        pass
            finally:
                # Flush buffered OAuth state, tasks & audit logs BEFORE signalling Tk mainloop to exit
                oauth_srv = getattr(self.runtime, "oauth", None)
                if oauth_srv is not None:
                    try:
                        oauth_srv.close(timeout=0.8)
                    except Exception:
                        pass
                try:
                    self.runtime.tasks.close(timeout=0.8)
                except Exception:
                    pass
                try:
                    self.runtime.event_bus.close(timeout=0.8)
                except Exception:
                    pass
                self._shutdown_done.set()
                if self._root is not None:
                    try:
                        self._root.after(0, self._destroy_tk)
                    except Exception:
                        pass
                # Guarantee process exits cleanly even if Tk/SSE/pystray threads linger
                time.sleep(0.5)
                os._exit(0)

        threading.Thread(target=_do_shutdown, name="win-mcp-guard-shutdown", daemon=True).start()

    def run(self, *, show_monitor_on_start: bool = True) -> None:
        self._root = tk.Tk()
        self._root.withdraw()

        self.runtime.approval.set_handler(self._tk_approval_handler)
        self.runtime.approval.set_pending_listener(lambda _n: self._refresh_indicators())
        self.runtime.add_status_listener(self._refresh_indicators)
        self.runtime.event_bus.subscribe(self._on_event)

        # Start HTTP MCP Server first so Quick/Named Tunnel connects to a live listener
        self._start_server_thread()

        if self.supervisor.enabled:
            threading.Thread(target=self.supervisor.start_all, name="win-mcp-guard-sup", daemon=True).start()

        self.runtime.event_bus.emit(
            kind="system",
            tool="win_mcp_guard",
            outcome="info",
            risk="low",
            summary=f"WinMCP Guard v{__version__} ({self.config.server.mode}) listening on http://{self.config.server.listen_host}:{self.config.server.listen_port}",
            detail=f"policy={self.runtime.mode}, mcp_url={self._current_mcp_url()}",
        )

        self._tray_icon = pystray.Icon(
            "win_mcp_guard",
            _get_status_icon(self._compute_visual_state()),
            f"WinMCP Guard v{__version__} — 运行中 ({self.runtime.mode})",
            menu=self._build_tray_menu(),
        )
        self._tray_icon.run_detached()

        if show_monitor_on_start:
            self._minimized = False
            self._root.after(250, self._open_web_console)
        else:
            # Explicit --minimized launch keeps running in tray unless user re-enables close-to-exit
            self._minimized = True
            self.runtime.set_exit_on_console_close(False)

        self.runtime.updater.start_background_checker(
            initial_delay_s=4.0,
            on_auto_apply=lambda: self.runtime.updater.apply_update(
                on_restart=self._restart_for_update,
                pending_approvals=self.runtime.approval.pending_count,
            ),
        )

        try:
            self._root.mainloop()
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown(from_mainloop_exit=True)
