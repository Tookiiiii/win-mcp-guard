"""Optional Windows capability pack: Everything search, UI Automation, host Python, image view.

Every tool is gated by its own ``config.windows.*`` switch. Enabling a pack whose dependency is
missing raises at construction time so the frozen tool surface never advertises a dead tool.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from .config import GuardConfig
from .packs import PackResult
from .path_utils import has_bad_windows_syntax, is_hardlink, is_reparse_point, is_under, path_has_forbidden
from .process_utils import minimal_env

_DEFAULT_MAX_RESULTS = 100
_MAX_RESULTS_LIMIT = 500
_EVERYTHING_TIMEOUT_S = 5.0
_GUI_TIMEOUT_S = 10.0
_GUI_MAX_DEPTH_DEFAULT = 4
_GUI_MAX_DEPTH_LIMIT = 8
_GUI_MAX_NODES = 400
_PY_TIMEOUT_DEFAULT = 45
_PY_TIMEOUT_LIMIT = 300
_STREAM_CAP_BYTES = 1024 * 1024
_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_IMAGE_MAX_EDGE = 4096
_SKIP_SCAN_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache"})
BLOCKED_ENV_PREFIXES = ("WIN_MCP_GUARD_", "LOCAL_SHELL_MCP_", "DOCKER_")
_BLOCKED_ENV_EXACT = frozenset({"CLOUDFLARE_TUNNEL_TOKEN"})

_GUI_ACTIONS = ("click", "focus", "input")


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    kwargs: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    if si_cls is not None:
        si = si_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def _kill_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
        return
    with contextlib.suppress(OSError):
        os.kill(pid, 9)


def _minimal_env() -> dict[str, str]:
    env = minimal_env()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _has_module(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(parsed, high))


def _supports_jpeg(image: Image.Image) -> bool:
    mode = image.mode
    return mode in {"RGB", "L", "CMYK", "YCbCr"}


_SCHEMAS: dict[str, dict[str, Any]] = {
    "everything_search": {
        "name": "everything_search",
        "description": (
            "Fast file search by name. Uses the Everything index when es.exe is available and "
            "falls back to a recursive workspace scan. Forbidden directories are filtered out."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "Query": {
                    "type": "string",
                    "description": "Filename fragment or glob pattern (e.g. 'report', '*.psd').",
                },
                "MaxResults": {
                    "type": "integer",
                    "description": "Maximum number of matches (default 100, max 500).",
                    "default": _DEFAULT_MAX_RESULTS,
                },
            },
            "required": ["Query"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    "gui_state": {
        "name": "gui_state",
        "description": (
            "Dump a compact UI Automation tree of the foreground window (or desktop when none) "
            "with control name, type, automation id and screen rectangle."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "MaxDepth": {
                    "type": "integer",
                    "description": "Tree depth to walk (default 4, max 8).",
                    "default": _GUI_MAX_DEPTH_DEFAULT,
                },
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
    "gui_action": {
        "name": "gui_action",
        "description": (
            "Act on a desktop control matched by name/type/automation id: click it, focus it, or "
            "type text into it. Only click, focus and input are supported."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "Action": {"type": "string", "enum": list(_GUI_ACTIONS), "description": "Action to perform."},
                "Target": {
                    "type": "string",
                    "description": "Control name, partial name, automation id, or exact control type (e.g. 'ButtonControl').",
                },
                "Text": {"type": "string", "description": "Text to type when Action is 'input'."},
            },
            "required": ["Action", "Target"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False},
    },
    "run_python": {
        "name": "run_python",
        "description": (
            "Run a Python snippet with the host interpreter and return stdout, stderr and exit code. "
            "Prefer one multi-step script over many small calls."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "Code": {"type": "string", "description": "Python source executed with -c."},
                "TimeoutS": {
                    "type": "integer",
                    "description": "Timeout in seconds (default 45, max 300).",
                    "default": _PY_TIMEOUT_DEFAULT,
                },
            },
            "required": ["Code"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    "image_view": {
        "name": "image_view",
        "description": (
            "View a local image file (PNG/JPEG/WebP/GIF/BMP/TIFF). Returns dimensions and the "
            "image downscaled to at most 4096 px on the longest edge."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "Path": {"type": "string", "description": "Image path inside the workspace."},
                "MaxBytes": {
                    "type": "integer",
                    "description": "Maximum accepted file size in bytes (default and max 10 MB).",
                    "default": _IMAGE_MAX_BYTES,
                },
            },
            "required": ["Path"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
}

_PACK_TOOLS: dict[str, tuple[str, ...]] = {
    "everything": ("everything_search",),
    "gui": ("gui_state", "gui_action"),
    "python": ("run_python",),
    "image": ("image_view",),
}


class WindowsToolset:
    def __init__(self, config: GuardConfig, runtime: Any = None):
        self._config = config
        self._runtime = runtime
        self._windows = config.windows
        self._workspace = config.workspace
        self._forbidden_segments = list(config.policy.forbidden_segments)
        self._forbidden_filenames = list(config.policy.forbidden_filenames)

        self._es_exe: str | None = None
        self._python_exe: str | None = None
        self._gui_module: Any = None
        self._gui_lock = threading.Lock()

        if self._windows.everything:
            # Everything is optional: without es.exe search degrades to a workspace scan.
            self._es_exe = self._resolve_es_exe()
        if self._windows.gui:
            if sys.platform != "win32":
                raise RuntimeError("windows.gui requires Windows (UI Automation is unavailable)")
            if not _has_module("uiautomation"):
                raise RuntimeError(
                    "windows.gui is enabled but the 'uiautomation' package is not installed "
                    "(pip install uiautomation)"
                )
            import uiautomation as auto

            self._gui_module = auto
        if self._windows.python:
            self._python_exe = self._resolve_python_exe()
            if self._python_exe is None:
                raise RuntimeError("windows.python is enabled but no Python interpreter could be resolved")

    # ---------- discovery ----------

    def _resolve_es_exe(self) -> str | None:
        configured = (self._windows.es_exe or "").strip()
        if configured:
            candidate = Path(configured)
            if candidate.is_file():
                return str(candidate)
            found = shutil.which(configured)
            if found:
                return found
        found = shutil.which("es")
        if found:
            return found
        sibling = Path(self._windows.everything_exe).with_name("es.exe")
        if sibling.is_file():
            return str(sibling)
        return None

    def _resolve_python_exe(self) -> str | None:
        configured = (self._windows.python_executable or "").strip()
        if configured:
            candidate = Path(configured)
            if candidate.is_file():
                return str(candidate)
            found = shutil.which(configured)
            if found:
                return found
        return sys.executable if sys.executable else None

    # ---------- surface ----------

    def available(self) -> dict[str, bool]:
        return {
            "everything": bool(self._windows.everything),
            "gui": bool(self._windows.gui) and self._gui_module is not None,
            "python": bool(self._windows.python) and self._python_exe is not None,
            "image": bool(self._windows.image),
        }

    def tool_schemas(self) -> list[dict[str, Any]]:
        available = self.available()
        schemas: list[dict[str, Any]] = []
        for pack, tools in _PACK_TOOLS.items():
            if not available.get(pack):
                continue
            for tool in tools:
                schemas.append(_SCHEMAS[tool])
        return schemas

    def handles(self, name: str) -> bool:
        return any(schema["name"] == name for schema in self.tool_schemas())

    async def close(self) -> None:
        return None

    # ---------- dispatch ----------

    async def call(self, name: str, arguments: dict[str, Any], session_id: str | None = None) -> PackResult:
        args = arguments or {}
        if name == "everything_search":
            return await self._everything_search(args, session_id)
        if name == "gui_state":
            return await self._gui_state(args)
        if name == "gui_action":
            return await self._gui_action(args)
        if name == "run_python":
            return await self._run_python(args)
        if name == "image_view":
            return await self._image_view(args, session_id)
        return PackResult({"ok": False, "tool": name, "error": f"unknown Windows pack tool: {name}"}, is_error=True)

    @staticmethod
    def _error(message: str) -> PackResult:
        return PackResult({"ok": False, "error": message}, is_error=True)

    # ---------- path helpers ----------

    def _allowed_roots(self, session_id: str | None = None) -> list[Path]:
        if self._runtime is not None:
            return [self._workspace, *self._runtime.allowed_roots(session_id)]
        return [self._workspace]

    def _inside_workspace(self, raw: str, session_id: str | None = None) -> Path | None:
        if has_bad_windows_syntax(raw):
            return None
        candidate = Path(os.path.expanduser(os.path.expandvars(raw)))
        if not candidate.is_absolute():
            candidate = self._workspace / candidate
        candidate = candidate.resolve(strict=False)
        if not any(is_under(candidate, root) for root in self._allowed_roots(session_id)):
            return None
        if is_reparse_point(candidate) or is_hardlink(candidate):
            return None
        return candidate

    def _forbidden_reason(self, path: Path) -> str | None:
        return path_has_forbidden(path, self._workspace, self._forbidden_segments, self._forbidden_filenames)

    def _filter_allowed(self, raw_paths: list[str]) -> list[str]:
        allowed: list[str] = []
        for raw in raw_paths:
            candidate = Path(raw)
            with contextlib.suppress(OSError):
                candidate = candidate.resolve(strict=False)
            if self._forbidden_reason(candidate):
                continue
            allowed.append(str(candidate) if raw and candidate.name else raw)
        return allowed

    # ---------- everything_search ----------

    async def _everything_search(self, args: dict[str, Any], session_id: str | None = None) -> PackResult:
        query = str(args.get("Query") or "").strip()
        if not query:
            return self._error("Query is required")
        max_results = _clamp_int(args.get("MaxResults"), _DEFAULT_MAX_RESULTS, 1, _MAX_RESULTS_LIMIT)

        engine = "scan"
        paths: list[str] = []
        timed_out = False
        if self._es_exe:
            try:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(self._run_es, query, max_results * 4 + 50),
                    timeout=_EVERYTHING_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                raw, timed_out = [], True
            except OSError:
                raw = []
            if raw or not timed_out:
                engine = "everything"
                paths = raw

        if engine == "scan":
            try:
                paths = await asyncio.wait_for(
                    asyncio.to_thread(self._scan_workspace, query, max_results * 4),
                    timeout=_EVERYTHING_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                timed_out = True

        allowed = [path for path in self._filter_allowed(paths) if any(is_under(Path(path), root) for root in self._allowed_roots(session_id))]
        matches = allowed[:max_results]
        return PackResult(
            {
                "ok": True,
                "engine": engine,
                "query": query,
                "count": len(matches),
                "total_matched": len(allowed),
                "truncated": len(allowed) > len(matches),
                "timed_out": timed_out,
                "matches": matches,
            }
        )

    def _run_es(self, query: str, limit: int) -> list[str]:
        assert self._es_exe is not None
        proc = subprocess.run(
            [self._es_exe, "-n", str(limit), "-full-path-and-name", query],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_EVERYTHING_TIMEOUT_S,
            env=_minimal_env(),
            check=False,
            **_hidden_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise OSError(_decode(proc.stderr).strip()[:300] or f"es.exe exited {proc.returncode}")
        return [line.strip() for line in _decode(proc.stdout).splitlines() if line.strip()]

    def _scan_workspace(self, query: str, limit: int) -> list[str]:
        pattern = query.lower()
        has_glob = any(ch in pattern for ch in "*?[")
        deadline = time.monotonic() + _EVERYTHING_TIMEOUT_S
        matches: list[str] = []
        stack = [self._workspace]
        while stack and len(matches) < limit:
            current = stack.pop()
            if time.monotonic() > deadline:
                break
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            for entry in entries:
                if len(matches) >= limit:
                    break
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.lower() in _SKIP_SCAN_DIRS or is_reparse_point(Path(entry.path)):
                            continue
                        stack.append(Path(entry.path))
                        continue
                except OSError:
                    continue
                name = entry.name.lower()
                hit = fnmatch.fnmatchcase(name, pattern) if has_glob else pattern in name
                if not hit:
                    continue
                if self._forbidden_reason(Path(entry.path)):
                    continue
                matches.append(entry.path)
        return matches

    # ---------- gui ----------

    def _require_gui(self) -> Any | None:
        if self._gui_module is None:
            return None
        return self._gui_module

    async def _gui_state(self, args: dict[str, Any]) -> PackResult:
        auto = self._require_gui()
        if auto is None:
            return self._error("windows.gui is not enabled")
        max_depth = _clamp_int(args.get("MaxDepth"), _GUI_MAX_DEPTH_DEFAULT, 0, _GUI_MAX_DEPTH_LIMIT)
        try:
            data = await asyncio.wait_for(
                asyncio.to_thread(self._collect_gui_state, auto, max_depth),
                timeout=_GUI_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            return self._error(f"gui_state timed out after {int(_GUI_TIMEOUT_S)}s")
        except Exception as exc:  # pragma: no cover - UI Automation failures are environment specific
            return self._error(f"gui_state failed: {exc}")
        return PackResult(data)

    def _collect_gui_state(self, auto: Any, max_depth: int) -> dict[str, Any]:
        with self._gui_lock:
            with auto.UIAutomationInitializerInThread():
                root = auto.GetRootControl()
                try:
                    foreground = root.GetForegroundControl()
                except Exception:
                    foreground = None
                target = foreground if foreground is not None else root
                title = (getattr(target, "Name", "") or "").strip()
                process_id = getattr(target, "ProcessId", None)
                nodes: list[dict[str, Any]] = []
                stack: list[tuple[Any, int]] = [(target, 0)]
                truncated = False
                while stack:
                    node, depth = stack.pop()
                    if len(nodes) >= _GUI_MAX_NODES:
                        truncated = True
                        break
                    try:
                        rect = node.BoundingRectangle
                        has_rect = rect.width() > 0 and rect.height() > 0
                        nodes.append(
                            {
                                "depth": depth,
                                "name": (node.Name or "").strip()[:120],
                                "type": node.ControlTypeName,
                                "automation_id": (getattr(node, "AutomationId", "") or "")[:80],
                                "rect": [rect.left, rect.top, rect.right, rect.bottom] if has_rect else None,
                            }
                        )
                        if depth >= max_depth:
                            continue
                        children = node.GetChildren()
                    except Exception:
                        continue
                    for child in reversed(children):
                        stack.append((child, depth + 1))
                return {
                    "ok": True,
                    "window_title": title[:160],
                    "process_id": process_id,
                    "max_depth": max_depth,
                    "count": len(nodes),
                    "truncated": truncated,
                    "controls": nodes,
                }

    async def _gui_action(self, args: dict[str, Any]) -> PackResult:
        auto = self._require_gui()
        if auto is None:
            return self._error("windows.gui is not enabled")
        action = str(args.get("Action") or "").strip().lower()
        if action not in _GUI_ACTIONS:
            return self._error(f"Action must be one of {', '.join(_GUI_ACTIONS)}")
        target = str(args.get("Target") or "").strip()
        if not target:
            return self._error("Target is required")
        text = str(args.get("Text") or "")
        if action == "input" and not text:
            return self._error("Text is required when Action is 'input'")
        try:
            data = await asyncio.wait_for(
                asyncio.to_thread(self._perform_gui_action, auto, action, target, text),
                timeout=_GUI_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            return self._error(f"gui_action timed out after {int(_GUI_TIMEOUT_S)}s")
        except _GuiActionError as exc:
            return self._error(str(exc))
        except Exception as exc:  # pragma: no cover - UI Automation failures are environment specific
            return self._error(f"gui_action failed: {exc}")
        return PackResult(data)

    def _perform_gui_action(self, auto: Any, action: str, target: str, text: str) -> dict[str, Any]:
        with self._gui_lock:
            with auto.UIAutomationInitializerInThread():
                control, matched_by = self._find_control(auto, target)
                if control is None:
                    raise _GuiActionError(f"no control matched {target!r}")
                name = (control.Name or "").strip()
                ctype = control.ControlTypeName
                if action == "click":
                    control.Click()
                    method = "click"
                elif action == "focus":
                    control.SetFocus()
                    method = "focus"
                else:
                    value_pattern = None
                    with contextlib.suppress(Exception):
                        value_pattern = control.GetPattern(auto.PatternId.ValuePattern)
                    if value_pattern is not None:
                        value_pattern.SetValue(text)
                        method = "value_pattern"
                    else:
                        control.SetFocus()
                        auto.SendKeys(text, waitTime=0.02)
                        method = "send_keys"
                return {
                    "ok": True,
                    "action": action,
                    "matched_by": matched_by,
                    "control": name[:120],
                    "type": ctype,
                    "automation_id": (getattr(control, "AutomationId", "") or "")[:80],
                    "method": method,
                    "chars": len(text) if action == "input" else None,
                }

    def _find_control(self, auto: Any, target: str) -> tuple[Any | None, str | None]:
        wanted = target.casefold()
        root = auto.GetRootControl()
        try:
            foreground = root.GetForegroundControl()
        except Exception:
            foreground = None
        start = foreground if foreground is not None else root
        fallback = None
        stack: list[tuple[Any, int]] = [(start, 0)]
        visited = 0
        while stack and visited < _GUI_MAX_NODES * 2:
            node, depth = stack.pop()
            visited += 1
            try:
                name = (node.Name or "").strip()
                automation_id = (getattr(node, "AutomationId", "") or "").strip()
                ctype = node.ControlTypeName or ""
                children = node.GetChildren() if depth < _GUI_MAX_DEPTH_LIMIT else []
            except Exception:
                continue
            if automation_id and automation_id.casefold() == wanted:
                return node, "automation_id"
            if name and name.casefold() == wanted:
                return node, "name"
            if ctype and ctype.casefold() == wanted:
                return node, "type"
            if fallback is None and name and wanted in name.casefold():
                fallback = node
            for child in reversed(children):
                stack.append((child, depth + 1))
        return fallback, "partial_name" if fallback is not None else None

    # ---------- run_python ----------

    async def _run_python(self, args: dict[str, Any]) -> PackResult:
        if self._python_exe is None:
            return self._error("windows.python is not enabled")
        code = args.get("Code")
        if not isinstance(code, str) or not code.strip():
            return self._error("Code is required")
        timeout_s = _clamp_int(args.get("TimeoutS"), _PY_TIMEOUT_DEFAULT, 1, _PY_TIMEOUT_LIMIT)
        out, err, exit_code, timed_out = await asyncio.to_thread(
            self._run_python_sync, self._python_exe, code, timeout_s
        )
        return PackResult(
            {
                "ok": exit_code == 0 and not timed_out,
                "python_executable": self._python_exe,
                "cwd": str(self._workspace),
                "exit_code": exit_code,
                "timed_out": timed_out,
                "stdout": _decode(out[: _STREAM_CAP_BYTES]),
                "stderr": _decode(err[: _STREAM_CAP_BYTES]),
                "stdout_truncated": len(out) > _STREAM_CAP_BYTES,
                "stderr_truncated": len(err) > _STREAM_CAP_BYTES,
            },
            is_error=exit_code != 0 or timed_out,
        )

    def _run_python_sync(self, executable: str, code: str, timeout_s: int) -> tuple[bytes, bytes, int | None, bool]:
        proc = subprocess.Popen(
            [executable, "-X", "utf8", "-c", code],
            cwd=str(self._workspace),
            env=_minimal_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_hidden_subprocess_kwargs(),
        )
        holders: list[bytearray] = [bytearray(), bytearray()]

        def _drain(pipe: Any, sink: bytearray) -> None:
            try:
                while True:
                    chunk = pipe.read(65536)
                    if not chunk:
                        break
                    if len(sink) < _STREAM_CAP_BYTES:
                        remaining = _STREAM_CAP_BYTES - len(sink)
                        sink.extend(chunk[:remaining])
                        if len(chunk) > remaining:
                            sink.append(0)
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    pipe.close()

        threads = [
            threading.Thread(target=_drain, args=(proc.stdout, holders[0]), daemon=True),
            threading.Thread(target=_drain, args=(proc.stderr, holders[1]), daemon=True),
        ]
        for thread in threads:
            thread.start()
        timed_out = False
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_pid_tree(proc.pid)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)
        for thread in threads:
            thread.join(timeout=2.0)
        return bytes(holders[0]), bytes(holders[1]), proc.returncode, timed_out

    # ---------- image_view ----------

    async def _image_view(self, args: dict[str, Any], session_id: str | None = None) -> PackResult:
        raw_path = args.get("Path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return self._error("Path is required")
        max_bytes = _clamp_int(args.get("MaxBytes"), _IMAGE_MAX_BYTES, 1, _IMAGE_MAX_BYTES)
        path = self._inside_workspace(raw_path, session_id)
        if path is None:
            return self._error("Path must be inside the workspace or a granted root")
        reason = self._forbidden_reason(path)
        if reason:
            return self._error(reason)
        if not path.is_file():
            return self._error(f"image not found: {path}")
        size = path.stat().st_size
        if size > max_bytes:
            return self._error(f"image is {size} bytes, above the {max_bytes} byte limit")
        payload = path.read_bytes()
        try:
            encoded, width, height, mime = await asyncio.to_thread(_encode_image, payload)
        except UnidentifiedImageError:
            return self._error(f"not a supported image file: {path}")
        except OSError as exc:
            return self._error(f"cannot read image: {exc}")
        return PackResult(
            data={"path": str(path), "width": width, "height": height, "bytes": size, "mime_type": mime},
            images=[(encoded, mime)],
        )


class _GuiActionError(RuntimeError):
    pass


def _encode_image(payload: bytes) -> tuple[bytes, int, int, str]:
    with Image.open(io.BytesIO(payload)) as opened:
        image = opened.copy()
    width, height = image.size
    if max(width, height) > _IMAGE_MAX_EDGE:
        image.thumbnail((_IMAGE_MAX_EDGE, _IMAGE_MAX_EDGE))
    if not _supports_jpeg(image):
        image = image.convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88)
    return buffer.getvalue(), width, height, "image/jpeg"
