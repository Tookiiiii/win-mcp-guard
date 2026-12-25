from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes as wt
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import EverythingToolConfig
from .policy import PolicyEngine
from .tool_types import CURRENT_SESSION_WORKSPACE

# Voidtools Everything IPC v2 constants (everything_ipc.h)
EVERYTHING_IPC_WNDCLASS = "EVERYTHING_TASKBAR_NOTIFICATION"
EVERYTHING_IPC_COPYDATA_QUERY2W = 18

EVERYTHING_IPC_MATCHCASE = 0x00000001
EVERYTHING_IPC_REGEX = 0x00000008

EVERYTHING_IPC_QUERY2_REQUEST_NAME = 0x00000001
EVERYTHING_IPC_QUERY2_REQUEST_PATH = 0x00000002
EVERYTHING_IPC_QUERY2_REQUEST_FULL_PATH_AND_NAME = 0x00000004
EVERYTHING_IPC_QUERY2_REQUEST_SIZE = 0x00000010
EVERYTHING_IPC_QUERY2_REQUEST_DATE_MODIFIED = 0x00000040

EVERYTHING_IPC_FOLDER = 0x00000001
EVERYTHING_IPC_SORT_DATE_MODIFIED_DESCENDING = 14

WM_COPYDATA = 0x004A
WM_TIMER = 0x0113
MSGFLT_ALLOW = 1


def _filetime_to_iso(ft: int) -> str | None:
    if ft <= 0 or ft == 0xFFFFFFFFFFFFFFFF:
        return None
    # Windows FILETIME: 100-ns ticks since 1601-01-01 UTC
    unix_ts = (ft - 116444736000000000) / 10_000_000.0
    if unix_ts < 0 or unix_ts > 4102444800:
        return None
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).isoformat()


_DEFAULT_NOISE_DIRS = (".venv", "venv", "__pycache__", "node_modules", ".git")
_EVERYTHING_CONTENT_MODIFIER_RE = re.compile(r"(?i)(?:^|[\s!(|\"'])[a-z0-9_-]*content\s*:")


def _active_noise_dirs(query: str, path_prefix: str | None) -> tuple[str, ...]:
    """Return noise dirs to exclude unless explicitly referenced in query or path_prefix."""
    hay = f"{query or ''} {path_prefix or ''}".casefold()
    return tuple(d for d in _DEFAULT_NOISE_DIRS if d not in hay)


def _is_noise_path(path_str: str, noise_dirs: tuple[str, ...]) -> bool:
    if not noise_dirs:
        return False
    parts = {p.casefold() for p in Path(path_str).parts}
    return any(d in parts for d in noise_dirs)


def _build_everything_query_string(
    query: str,
    *,
    path_prefix: str | None = None,
    extensions: list[str] | None = None,
    files_only: bool = False,
    folders_only: bool = False,
    regex: bool = False,
    exclude_noise: bool = True,
) -> str:
    parts: list[str] = []
    if path_prefix:
        cleaned = path_prefix.strip().strip('"').rstrip("\\") + "\\"
        parts.append(f'"{cleaned}"')
    if extensions:
        exts = [e.lstrip(".").strip() for e in extensions if e and e.strip()]
        if exts:
            parts.append("ext:" + ";".join(exts))
    if files_only and not folders_only:
        parts.append("file:")
    elif folders_only and not files_only:
        parts.append("folder:")
    if exclude_noise:
        for nd in _active_noise_dirs(query, path_prefix):
            parts.append(f"!\\{nd}\\")
    if regex:
        parts.append(f"regex:{query}")
    else:
        parts.append(query)
    return " ".join(p for p in parts if p)


if sys.platform == "win32":
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

    class COPYDATASTRUCT(ctypes.Structure):
        _fields_ = [
            ("dwData", ctypes.c_size_t),
            ("cbData", wt.DWORD),
            ("lpData", ctypes.c_void_p),
        ]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.UINT),
            ("style", wt.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
            ("hIconSm", wt.HICON),
        ]

    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32

    _user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.DefWindowProcW.restype = LRESULT
    _user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    _user32.FindWindowW.restype = wt.HWND
    _user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.SendMessageW.restype = LRESULT
    _user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wt.HWND
    _user32.DestroyWindow.argtypes = [wt.HWND]
    _user32.DestroyWindow.restype = wt.BOOL
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wt.ATOM
    _user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
    _user32.UnregisterClassW.restype = wt.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    _user32.GetMessageW.restype = wt.BOOL
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.PostQuitMessage.argtypes = [ctypes.c_int]
    _user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
    _user32.SetTimer.restype = ctypes.c_size_t
    _user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
    try:
        _user32.ChangeWindowMessageFilterEx.argtypes = [wt.HWND, wt.UINT, wt.DWORD, ctypes.c_void_p]
        _user32.ChangeWindowMessageFilterEx.restype = wt.BOOL
    except AttributeError:
        pass
    _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wt.HMODULE


def _parse_ipc_list2(buf: bytes) -> tuple[int, list[dict[str, Any]]]:
    if len(buf) < 20:
        return 0, []
    totitems, numitems, _offset, req_flags, _sort = struct.unpack_from("<5I", buf, 0)
    results: list[dict[str, Any]] = []
    header_end = 20

    for idx in range(numitems):
        item_pos = header_end + idx * 8
        if item_pos + 8 > len(buf):
            break
        flags, data_offset = struct.unpack_from("<2I", buf, item_pos)
        is_dir = bool(flags & EVERYTHING_IPC_FOLDER)
        pos = data_offset

        full_path = ""
        size: int | None = None
        modified: str | None = None

        if req_flags & EVERYTHING_IPC_QUERY2_REQUEST_FULL_PATH_AND_NAME:
            if pos + 4 > len(buf):
                break
            char_len = struct.unpack_from("<I", buf, pos)[0]
            pos += 4
            byte_len = char_len * 2
            if pos + byte_len > len(buf):
                break
            full_path = buf[pos : pos + byte_len].decode("utf-16-le", errors="replace")
            pos += byte_len + 2  # null terminator WCHAR

        if req_flags & EVERYTHING_IPC_QUERY2_REQUEST_SIZE:
            if pos + 8 <= len(buf):
                raw_size = struct.unpack_from("<q", buf, pos)[0]
                pos += 8
                if raw_size >= 0 and not is_dir:
                    size = raw_size

        if req_flags & EVERYTHING_IPC_QUERY2_REQUEST_DATE_MODIFIED:
            if pos + 8 <= len(buf):
                raw_ft = struct.unpack_from("<Q", buf, pos)[0]
                pos += 8
                modified = _filetime_to_iso(raw_ft)

        if full_path:
            results.append({
                "path": full_path,
                "is_dir": is_dir,
                "size": size,
                "modified": modified,
            })

    return int(totitems), results


_IPC_CLASS_LOCK = threading.Lock()
_IPC_CLASS_NAME: str | None = None
_IPC_WNDPROC_REF: Any = None
_IPC_PENDING_REPLIES: dict[int, dict[str, bytes | None]] = {}
_IPC_REPLY_MSG_ID = 0x574D4701  # 'WMG\x01'


def _ensure_ipc_window_class(hinst: Any) -> str | None:
    global _IPC_CLASS_NAME, _IPC_WNDPROC_REF
    with _IPC_CLASS_LOCK:
        if _IPC_CLASS_NAME is not None:
            return _IPC_CLASS_NAME

        class_name = f"WinMCPGuardEverythingIPC_{os.getpid()}"

        def _wnd_proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_COPYDATA and lparam:
                cds = ctypes.cast(lparam, ctypes.POINTER(COPYDATASTRUCT)).contents
                if cds.dwData == _IPC_REPLY_MSG_ID and cds.lpData and cds.cbData > 0:
                    holder = _IPC_PENDING_REPLIES.get(int(hwnd))
                    if holder is not None:
                        holder["data"] = ctypes.string_at(cds.lpData, cds.cbData)
                    _user32.PostQuitMessage(0)
                    return 1
            elif msg == WM_TIMER:
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        proc_ref = WNDPROC(_wnd_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name

        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            return None
        _IPC_WNDPROC_REF = proc_ref
        _IPC_CLASS_NAME = class_name
        return class_name


def _query_everything_ipc_sync(
    query_str: str,
    *,
    max_results: int,
    case_sensitive: bool = False,
    timeout_ms: int = 4000,
) -> tuple[int, list[dict[str, Any]]] | None:
    if sys.platform != "win32":
        return None

    target_hwnd = _user32.FindWindowW(EVERYTHING_IPC_WNDCLASS, None)
    if not target_hwnd:
        return None

    hinst = _kernel32.GetModuleHandleW(None)
    class_name = _ensure_ipc_window_class(hinst)
    if not class_name:
        return None

    reply_holder: dict[str, bytes | None] = {"data": None}
    hwnd = 0
    timer_id = 1
    try:
        # Message-only hidden window (HWND_MESSAGE = -3) using cached process-wide window class
        hwnd = _user32.CreateWindowExW(
            0, class_name, "WinMCPGuardIPC", 0, 0, 0, 0, 0,
            wt.HWND(-3), None, hinst, None,
        )
        if not hwnd:
            return None

        _IPC_PENDING_REPLIES[int(hwnd)] = reply_holder

        # Allow elevated Everything.exe to send WM_COPYDATA replies back to our non-elevated window (UIPI)
        try:
            _user32.ChangeWindowMessageFilterEx(hwnd, WM_COPYDATA, MSGFLT_ALLOW, None)
        except Exception:
            pass

        search_flags = EVERYTHING_IPC_MATCHCASE if case_sensitive else 0
        request_flags = (
            EVERYTHING_IPC_QUERY2_REQUEST_FULL_PATH_AND_NAME
            | EVERYTHING_IPC_QUERY2_REQUEST_SIZE
            | EVERYTHING_IPC_QUERY2_REQUEST_DATE_MODIFIED
        )
        encoded_query = (query_str + "\x00").encode("utf-16-le")
        header = struct.pack(
            "<7I",
            int(hwnd) & 0xFFFFFFFF,
            _IPC_REPLY_MSG_ID,
            search_flags,
            0,  # offset
            max_results,
            request_flags,
            EVERYTHING_IPC_SORT_DATE_MODIFIED_DESCENDING,
        )
        payload = header + encoded_query
        buf = ctypes.create_string_buffer(payload, len(payload))

        cds = COPYDATASTRUCT()
        cds.dwData = EVERYTHING_IPC_COPYDATA_QUERY2W
        cds.cbData = len(payload)
        cds.lpData = ctypes.cast(buf, ctypes.c_void_p)

        _user32.SetTimer(hwnd, timer_id, timeout_ms, None)
        sent = _user32.SendMessageW(
            target_hwnd,
            WM_COPYDATA,
            wt.WPARAM(hwnd),
            wt.LPARAM(ctypes.addressof(cds)),
        )
        if not sent:
            return None

        msg = wt.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), hwnd, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        if hwnd:
            _IPC_PENDING_REPLIES.pop(int(hwnd), None)
            _user32.KillTimer(hwnd, timer_id)
            _user32.DestroyWindow(hwnd)

    if reply_holder["data"] is None:
        return None
    return _parse_ipc_list2(reply_holder["data"])


class EverythingClient:
    """Millisecond whole-PC file search with policy forbidden-zone filtering."""

    def __init__(self, config: EverythingToolConfig, policy: PolicyEngine):
        self._config = config
        self._policy = policy

    def _find_es_cli(self) -> str | None:
        if self._config.es_path and Path(self._config.es_path).exists():
            return self._config.es_path
        return shutil.which("es") or shutil.which("es.exe")

    def _ensure_everything_running(self) -> bool:
        if sys.platform != "win32":
            return False
        if _user32.FindWindowW(EVERYTHING_IPC_WNDCLASS, None):
            return True
        if not self._config.auto_start_everything:
            return False
        exe = self._config.everything_exe_path
        if not exe or not Path(exe).exists():
            return False
        try:
            subprocess.Popen(
                [exe, "-startup"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
        except OSError:
            return False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if _user32.FindWindowW(EVERYTHING_IPC_WNDCLASS, None):
                return True
            time.sleep(0.15)
        return False

    def _query_es_cli(
        self,
        query_str: str,
        *,
        max_results: int,
        case_sensitive: bool,
    ) -> list[dict[str, Any]] | None:
        es_bin = self._find_es_cli()
        if not es_bin:
            return None
        cmd = [es_bin, "-n", str(max_results)]
        if case_sensitive:
            cmd.append("-case")
        cmd.append(query_str)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=6,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        items: list[dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            p = line.strip()
            if not p:
                continue
            path_obj = Path(p)
            is_dir = False
            size = None
            try:
                st = path_obj.stat()
                is_dir = path_obj.is_dir()
                size = None if is_dir else st.st_size
            except OSError:
                pass
            items.append({"path": p, "is_dir": is_dir, "size": size, "modified": None})
        return items

    def _scandir_fallback(
        self,
        query: str,
        *,
        max_results: int,
        path_prefix: str | None,
        extensions: list[str] | None,
        regex: bool,
        case_sensitive: bool,
        files_only: bool,
        folders_only: bool,
        exclude_noise: bool = True,
    ) -> list[dict[str, Any]]:
        noise_dirs = set(_active_noise_dirs(query, path_prefix)) if exclude_noise else set()
        roots: list[Path] = []
        if path_prefix:
            roots = [Path(path_prefix)]
        elif self._config.fallback_scan_roots:
            roots = [Path(r) for r in self._config.fallback_scan_roots]
        elif self._policy.writable_roots:
            roots = list(self._policy.writable_roots)
        else:
            roots = [self._policy.default_workspace]

        ext_set = {e.lstrip(".").casefold() for e in (extensions or []) if e.strip()}
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(query if regex else re.escape(query), flags)
        results: list[dict[str, Any]] = []
        deadline = time.monotonic() + 4.0

        def _is_junction(entry: os.DirEntry[str]) -> bool:
            fn = getattr(entry, "is_junction", None)
            if callable(fn):
                try:
                    return bool(fn())
                except OSError:
                    return False
            if sys.platform == "win32":
                try:
                    attrs = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
                    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))
                except OSError:
                    return False
            return False

        def walk(directory: Path, depth: int, parent_safe: bool) -> None:
            if depth > 6 or len(results) >= max_results or time.monotonic() > deadline:
                return
            if not parent_safe and self._policy.is_forbidden_path(str(directory)):
                return
            try:
                with os.scandir(directory) as it:
                    for entry in it:
                        if len(results) >= max_results or time.monotonic() > deadline:
                            return
                        full = entry.path
                        is_link = entry.is_symlink() or _is_junction(entry)
                        if parent_safe and not is_link:
                            if self._policy.forbidden_reason_lexical(full) is not None:
                                continue
                        elif self._policy.is_forbidden_path(full):
                            continue
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue
                        name = entry.name
                        if is_dir and noise_dirs and name.casefold() in noise_dirs:
                            continue

                        matched = bool(pattern.search(name))
                        if matched:
                            if files_only and is_dir:
                                matched = False
                            if folders_only and not is_dir:
                                matched = False
                            if ext_set and not is_dir:
                                suffix = Path(name).suffix.lstrip(".").casefold()
                                if suffix not in ext_set:
                                    matched = False
                        if matched:
                            size = None
                            if not is_dir:
                                try:
                                    size = entry.stat(follow_symlinks=False).st_size
                                except OSError:
                                    pass
                            results.append({"path": full, "is_dir": is_dir, "size": size, "modified": None})
                        if is_dir:
                            walk(Path(full), depth + 1, parent_safe and not is_link)
            except OSError:
                return

        for root in roots:
            if root.exists():
                if self._policy.is_forbidden_path(str(root)):
                    continue
                walk(root, 0, True)
        return results

    def search(
        self,
        *,
        query: str,
        max_results: int = 50,
        path_prefix: str | None = None,
        extensions: list[str] | None = None,
        regex: bool = False,
        case_sensitive: bool = False,
        files_only: bool = False,
        folders_only: bool = False,
        exclude_noise: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()

        # Block Everything file-content search modifiers (`content:`, `utf8content:`, etc.)
        # which could otherwise serve as a side-channel oracle against forbidden files.
        if _EVERYTHING_CONTENT_MODIFIER_RE.search(query or ""):
            return {
                "ok": False,
                "error": "Everything content: modifiers are blocked by security policy; use file_grep for file contents.",
            }

        # Resolve relative path_prefix (e.g. "." or "src") against session/default workspace
        resolved_prefix: str | None = None
        if path_prefix and path_prefix.strip():
            session_ws = CURRENT_SESSION_WORKSPACE.get()
            lex_p, _ = self._policy.resolve_tool_paths(path_prefix.strip(), base=session_ws)
            resolved_prefix = str(lex_p)

        # Refuse scoped search directly inside a forbidden path
        if resolved_prefix and self._policy.is_forbidden_path(resolved_prefix):
            return {
                "ok": False,
                "error": f"path_prefix is inside a WinMCP Guard forbidden zone: {path_prefix}",
            }

        active_noise = _active_noise_dirs(query, resolved_prefix) if exclude_noise else ()
        query_str = _build_everything_query_string(
            query,
            path_prefix=resolved_prefix,
            extensions=extensions,
            files_only=files_only,
            folders_only=folders_only,
            regex=regex,
            exclude_noise=exclude_noise,
        )

        # Over-fetch slightly so forbidden-zone filtering still leaves up to max_results items
        fetch_limit = min(400, max_results + 50)
        engine = "scandir_fallback"
        total_available: int | None = None
        raw_items: list[dict[str, Any]] | None = None

        # 1. Try native Win32 Everything IPC FIRST (zero subprocess spawn, includes size & mtime in 1 reply)
        if self._ensure_everything_running():
            ipc_res = _query_everything_ipc_sync(
                query_str, max_results=fetch_limit, case_sensitive=case_sensitive
            )
            if ipc_res is not None:
                engine = "everything_ipc"
                total_available, raw_items = ipc_res

        # 2. Fallback to es.exe CLI if IPC unavailable
        if raw_items is None:
            es_items = self._query_es_cli(query_str, max_results=fetch_limit, case_sensitive=case_sensitive)
            if es_items is not None:
                engine = "es_cli"
                raw_items = es_items

        # 3. Graceful fallback to bounded scandir if Everything isn't available
        already_policy_checked = False
        if raw_items is None:
            engine = "scandir_fallback"
            raw_items = self._scandir_fallback(
                query,
                max_results=max_results,
                path_prefix=resolved_prefix,
                extensions=extensions,
                regex=regex,
                case_sensitive=case_sensitive,
                files_only=files_only,
                folders_only=folders_only,
                exclude_noise=exclude_noise,
            )
            already_policy_checked = True

        safe_results: list[dict[str, Any]] = []
        filtered_forbidden = 0
        filtered_noise = 0
        for item in raw_items:
            p = item.get("path", "")
            if not p:
                continue
            if not already_policy_checked and self._policy.is_forbidden_path(p):
                filtered_forbidden += 1
                continue
            if not already_policy_checked and active_noise and _is_noise_path(p, active_noise):
                filtered_noise += 1
                continue
            safe_results.append(item)
            if len(safe_results) >= max_results:
                break

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        # Never expose forbidden-zone hit counts or raw totals reflecting forbidden matches (prevents 1-bit oracle)
        safe_total = (
            max(len(safe_results), total_available - filtered_forbidden)
            if (total_available is not None and filtered_forbidden == 0)
            else (len(safe_results) if filtered_forbidden > 0 else total_available)
        )
        payload: dict[str, Any] = {
            "ok": True,
            "engine": engine,
            "query": query_str,
            "elapsed_ms": elapsed_ms,
            "count": len(safe_results),
            "total_available": safe_total,
            "filtered_noise_count": filtered_noise,
            "results": safe_results,
        }
        if engine == "scandir_fallback":
            payload["hint"] = (
                "Everything IPC was unavailable (start Everything.exe or install Everything Service "
                "for <20ms whole-PC search); fell back to bounded directory scan."
            )
        return payload

    async def search_async(self, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(self.search, **kwargs)
