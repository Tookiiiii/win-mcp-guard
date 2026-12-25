from __future__ import annotations

import contextlib
import ctypes
import sys
import time
from collections import deque
from typing import Any, Callable

from .tool_types import ToolOutput, _encode_image_for_llm

_DPI_INITIALIZED = False
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002

_UIA_INTERACTIVE_TYPES = frozenset({
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "TabItemControl",
    "MenuItemControl",
    "HyperlinkControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "ComboBoxControl",
    "ListItemControl",
    "TreeItemControl",
    "SliderControl",
    "DataItemControl",
    "SplitButtonControl",
    "SpinnerControl",
})
_UIA_CONTAINER_TYPES = frozenset({
    "PaneControl",
    "GroupControl",
    "CustomControl",
    "WindowControl",
    "ToolBarControl",
    "MenuBarControl",
    "ScrollBarControl",
    "ThumbControl",
    "HeaderControl",
    "TableControl",
    "ListControl",
    "TreeControl",
    "TabControl",
})


def _ensure_dpi_aware() -> None:
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED or sys.platform != "win32":
        return
    _DPI_INITIALIZED = True
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # Per-Monitor DPI Aware
        return
    except Exception:
        pass
    with contextlib.suppress(Exception):
        ctypes.windll.user32.SetProcessDPIAware()


def _win32_get_clipboard_text() -> str | None:
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]

    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return None
    try:
        handle = user32.GetClipboardData(_CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win32_set_clipboard_text(text: str) -> bool:
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.argtypes = []
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]

    encoded = (text + "\x00").encode("utf-16-le")
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return False

    hmem = None
    try:
        user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            kernel32.GlobalFree(hmem)
            return False
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not user32.SetClipboardData(_CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        hmem = None  # Ownership transferred to OS
        return True
    finally:
        user32.CloseClipboard()


def _paste_text_preserving_clipboard(
    auto_mod: Any,
    text: str,
    *,
    get_clip: Callable[[], str | None] | None = None,
    set_clip: Callable[[str], bool] | None = None,
) -> bool:
    """Paste UTF-8/Chinese text via Ctrl+V while preserving and restoring the user's clipboard."""
    getter = get_clip or _win32_get_clipboard_text
    setter = set_clip or _win32_set_clipboard_text
    previous = getter()
    if not setter(text):
        return False
    try:
        time.sleep(0.04)
        auto_mod.SendKeys("{Ctrl}v", waitTime=0.04)
        time.sleep(0.14)
        return True
    finally:
        if previous is not None:
            setter(previous)


class GuiToolsMixin:
    """Windows Desktop UIA automation (deep BFS control tree, IME-safe paste, 20-step batch macros)."""

    _tcfg: Any

    def _find_uia_window(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None = None,
        title_contains: str | None = None,
    ) -> Any | None:
        title_filter = (title_contains or "").casefold().strip()
        if hwnd is None and not title_filter:
            return None
        if hwnd is not None:
            with contextlib.suppress(Exception):
                direct = auto_mod.ControlFromHandle(int(hwnd))
                if direct is not None:
                    return direct
        root = auto_mod.GetRootControl()
        for ctrl in root.GetChildren():
            try:
                if hwnd is not None and int(ctrl.NativeWindowHandle) == int(hwnd):
                    return ctrl
                if title_filter and title_filter in (ctrl.Name or "").casefold():
                    return ctrl
            except Exception:
                continue
        return None

    def _collect_uia_elements(
        self,
        target: Any,
        *,
        max_depth: int,
        max_elements: int,
        include_containers: bool = False,
        max_visited: int = 2500,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """Deep BFS UIA collector that traverses layout containers without wasting quota on empty wrappers."""
        elements: list[dict[str, Any]] = []
        queue: deque[tuple[Any, int]] = deque([(target, 0)])
        visited = 0
        truncated = False

        while queue and len(elements) < max_elements and visited < max_visited:
            node, depth = queue.popleft()
            visited += 1
            try:
                name = (node.Name or "").strip()
                ctype = str(node.ControlTypeName or "")
                aid = (getattr(node, "AutomationId", "") or "").strip()
                nr = node.BoundingRectangle
                has_rect = nr is not None and nr.width() > 0 and nr.height() > 0

                should_emit = False
                if ctype in _UIA_INTERACTIVE_TYPES:
                    should_emit = bool(name or aid or has_rect)
                elif include_containers:
                    should_emit = bool(name or aid)
                elif ctype not in _UIA_CONTAINER_TYPES:
                    should_emit = bool(name)

                if should_emit:
                    item: dict[str, Any] = {
                        "type": ctype,
                        "name": name[:120],
                        "automation_id": aid[:80],
                        "rect": [nr.left, nr.top, nr.right, nr.bottom] if has_rect else None,
                        "center": [(nr.left + nr.right) // 2, (nr.top + nr.bottom) // 2] if has_rect else None,
                    }
                    elements.append(item)

                if depth < max_depth:
                    for ch in node.GetChildren():
                        queue.append((ch, depth + 1))
            except Exception:
                continue

        if queue and (len(elements) >= max_elements or visited >= max_visited):
            truncated = True
        return elements, visited, truncated

    def _find_uia_control(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None,
        control_name: str | None,
        control_type: str | None,
        max_depth: int | None = None,
        max_visited: int = 2500,
    ) -> Any | None:
        root = auto_mod.ControlFromHandle(int(hwnd)) if hwnd is not None else auto_mod.GetRootControl()
        if root is None:
            return None
        name_q = (control_name or "").casefold().strip()
        type_q = (control_type or "").casefold().strip()
        depth_limit = max(8, min(int(max_depth or self._tcfg.gui_state_max_depth), 24))

        queue: deque[tuple[Any, int]] = deque([(root, 0)])
        best_partial = None
        visited = 0
        while queue and visited < max_visited:
            node, depth = queue.popleft()
            visited += 1
            if depth > depth_limit:
                continue
            try:
                n_name = (node.Name or "").strip()
                n_type = (node.ControlTypeName or "")
                type_ok = (not type_q) or (n_type.casefold() == type_q)
                if type_ok and name_q:
                    if n_name.casefold() == name_q:
                        return node
                    if best_partial is None and name_q in n_name.casefold():
                        best_partial = node
                elif type_ok and not name_q and depth > 0:
                    return node
                if depth < depth_limit:
                    for ch in node.GetChildren():
                        queue.append((ch, depth + 1))
            except Exception:
                continue
        return best_partial

    def _gui_list(self) -> ToolOutput:
        import uiautomation as auto

        _ensure_dpi_aware()
        with auto.UIAutomationInitializerInThread():
            root = auto.GetRootControl()
            windows = []
            for ctrl in root.GetChildren():
                try:
                    title = (ctrl.Name or "").strip()
                    rect = ctrl.BoundingRectangle
                    if not title or rect.width() <= 0 or rect.height() <= 0:
                        continue
                    hwnd = int(ctrl.NativeWindowHandle)
                    minimized = bool(ctypes.windll.user32.IsIconic(hwnd)) if hwnd else False
                    windows.append({
                        "hwnd": hwnd,
                        "title": title[:160],
                        "class_name": ctrl.ClassName,
                        "pid": ctrl.ProcessId,
                        "minimized": minimized,
                        "rect": [rect.left, rect.top, rect.right, rect.bottom],
                    })
                except Exception:
                    continue
        return ToolOutput({"ok": True, "count": len(windows), "windows": windows[:60]})

    def _gui_state(self, args: dict[str, Any]) -> ToolOutput:
        import uiautomation as auto
        from PIL import ImageGrab

        _ensure_dpi_aware()
        hwnd = args.get("hwnd")
        title_filter = str(args.get("title_contains") or "").strip()
        shot_explicit = ("screenshot" in args and args["screenshot"] is not None)
        want_shot = bool(args["screenshot"]) if shot_explicit else bool(self._tcfg.gui_state_default_screenshot)
        max_elements = max(10, min(int(args.get("max_elements") or 120), 300))
        max_depth = max(1, min(int(args.get("max_depth") or self._tcfg.gui_state_max_depth), 24))
        include_containers = bool(args.get("include_containers", False))

        elements: list[dict[str, Any]] = []
        visited_nodes = 0
        tree_truncated = False
        bbox: tuple[int, int, int, int] | None = None
        target_title = "Desktop"
        target_hwnd: int | None = None
        minimized = False

        with auto.UIAutomationInitializerInThread():
            target = self._find_uia_window(
                auto,
                hwnd=int(hwnd) if hwnd is not None else None,
                title_contains=title_filter,
            )

            if target is not None:
                target_title = target.Name or ""
                target_hwnd = int(getattr(target, "NativeWindowHandle", 0) or 0) or None
                minimized = bool(ctypes.windll.user32.IsIconic(target_hwnd)) if (target_hwnd and sys.platform == "win32") else False
                if not minimized:
                    r = target.BoundingRectangle
                    if (
                        r is not None
                        and r.width() > 0
                        and r.height() > 0
                        and r.right > r.left
                        and r.bottom > r.top
                        and r.left > -10000
                        and r.top > -10000
                    ):
                        # Preserve negative coordinates on secondary monitors positioned left/above primary
                        bbox = (r.left, r.top, r.right, r.bottom)

                elements, visited_nodes, tree_truncated = self._collect_uia_elements(
                    target,
                    max_depth=max_depth,
                    max_elements=max_elements,
                    include_containers=include_containers,
                )

        images: list[tuple[bytes, str]] = []
        screenshot_meta: dict[str, Any] = {"attached": False}
        if want_shot and not minimized:
            icfg = self._tcfg.image
            req_fmt = str(args.get("image_format") or icfg.format).strip().lower()
            if req_fmt not in {"jpeg", "png", "webp"}:
                req_fmt = icfg.format
            img = ImageGrab.grab(bbox=bbox, all_screens=(bbox is not None))
            encoded, mime = _encode_image_for_llm(
                img,
                max_side=icfg.max_side,
                fmt=req_fmt,
                quality=icfg.quality,
            )
            images.append((encoded, mime))
            screenshot_meta = {
                "attached": True,
                "mime_type": mime,
                "bytes": len(encoded),
                "width": img.size[0],
                "height": img.size[1],
            }
        elif not want_shot:
            screenshot_meta["reason"] = "disabled_by_request" if shot_explicit else "disabled_by_default"
        elif minimized:
            screenshot_meta["reason"] = "window_minimized"

        return ToolOutput(
            data={
                "ok": True,
                "window_title": target_title,
                "hwnd": target_hwnd,
                "minimized": minimized,
                "bbox": list(bbox) if bbox else None,
                "screenshot": screenshot_meta,
                "max_depth": max_depth,
                "visited_nodes": visited_nodes,
                "truncated": tree_truncated,
                "element_count": len(elements),
                "elements": elements,
                **({"hint": "Target window is minimized; focus/restore it before capturing screenshot."} if minimized else {}),
            },
            images=images,
        )

    def _execute_single_gui_step(
        self,
        auto_mod: Any,
        step_args: dict[str, Any],
        *,
        default_hwnd: int | None = None,
        default_title: str | None = None,
    ) -> dict[str, Any]:
        action = str(step_args.get("action") or "").strip()
        if not action:
            return {"ok": False, "error": "Missing 'action' in gui_action step"}

        if action == "wait":
            ms = max(0, min(int(step_args.get("ms") if step_args.get("ms") is not None else 250), 5000))
            time.sleep(ms / 1000.0)
            return {"ok": True, "action": "wait", "ms": ms}

        x = step_args.get("x")
        y = step_args.get("y")
        hwnd = step_args.get("hwnd")
        if hwnd is None:
            hwnd = default_hwnd
        title_contains = str(step_args.get("title_contains") or default_title or "").strip()
        control_name = step_args.get("control_name")
        control_type = step_args.get("control_type")
        text = str(step_args.get("text") or "")

        if hwnd is None and title_contains:
            win_found = self._find_uia_window(auto_mod, title_contains=title_contains)
            if win_found is not None:
                hwnd = int(getattr(win_found, "NativeWindowHandle", 0) or 0) or None

        if hwnd is not None:
            win_ctrl = auto_mod.ControlFromHandle(int(hwnd))
            if win_ctrl:
                win_ctrl.SetFocus()

        matched_ctrl = None
        if control_name or control_type:
            matched_ctrl = self._find_uia_control(
                auto_mod,
                hwnd=int(hwnd) if hwnd is not None else None,
                control_name=str(control_name) if control_name else None,
                control_type=str(control_type) if control_type else None,
            )
            if matched_ctrl is None and action in {"click_control", "set_value"}:
                return {
                    "ok": False,
                    "action": action,
                    "error": f"UI control not found (name={control_name!r}, type={control_type!r})",
                }
            if matched_ctrl is not None and (x is None or y is None):
                r = matched_ctrl.BoundingRectangle
                if r is not None and r.width() > 0 and r.height() > 0:
                    x = (r.left + r.right) // 2
                    y = (r.top + r.bottom) // 2

        if action == "focus":
            if matched_ctrl is not None:
                matched_ctrl.SetFocus()
            return {"ok": True, "action": "focus", "hwnd": hwnd}

        if action in {"click", "click_control"}:
            if matched_ctrl is not None and x is None:
                matched_ctrl.Click()
            else:
                if x is None or y is None:
                    return {"ok": False, "action": action, "error": "x and y (or a resolvable control_name) are required"}
                auto_mod.Click(int(x), int(y))
        elif action == "double_click":
            if x is None or y is None:
                return {"ok": False, "action": action, "error": "x and y are required for double_click"}
            auto_mod.DoubleClick(int(x), int(y))
        elif action == "right_click":
            if x is None or y is None:
                return {"ok": False, "action": action, "error": "x and y are required for right_click"}
            auto_mod.RightClick(int(x), int(y))
        elif action == "set_value":
            if matched_ctrl is not None:
                vp = matched_ctrl.GetPattern(auto_mod.PatternId.ValuePattern)
                if vp is not None:
                    vp.SetValue(text)
                    return {"ok": True, "action": "set_value", "method": "ValuePattern", "control": matched_ctrl.Name}
                matched_ctrl.SetFocus()
            ok = _paste_text_preserving_clipboard(auto_mod, text)
            return {"ok": ok, "action": "set_value", "method": "clipboard_paste"}
        elif action in {"type_text", "paste_text"}:
            if matched_ctrl is not None:
                matched_ctrl.SetFocus()
            elif x is not None and y is not None:
                auto_mod.Click(int(x), int(y))
            has_non_ascii = any(ord(ch) > 127 for ch in text)
            # SendKeys interprets `{...}` as live hotkeys (e.g. `{Alt}{F4}`, `{Win}r`) and mishandles newlines;
            # route any text containing braces/newlines/non-ASCII through clipboard-preserving paste.
            has_sendkeys_special = any(ch in "{}\r\n\t" for ch in text)
            use_paste = (action == "paste_text") or bool(step_args.get("paste")) or has_non_ascii or has_sendkeys_special
            if use_paste:
                ok = _paste_text_preserving_clipboard(auto_mod, text)
                return {"ok": ok, "action": action, "method": "clipboard_paste_restored", "chars": len(text)}
            auto_mod.SendKeys(text, waitTime=0.02)
            return {"ok": True, "action": action, "method": "send_keys", "chars": len(text)}
        elif action == "hotkey":
            auto_mod.SendKeys(str(step_args.get("keys") or ""), waitTime=0.05)
        elif action == "scroll":
            delta = int(step_args.get("delta") or -3)
            if delta < 0:
                auto_mod.WheelDown(wheelTimes=abs(delta))
            else:
                auto_mod.WheelUp(wheelTimes=abs(delta))
        else:
            return {"ok": False, "action": action, "error": f"Unsupported gui_action: {action}"}

        return {"ok": True, "action": action, "x": x, "y": y, "control": getattr(matched_ctrl, "Name", None)}

    def _capture_post_action_state(
        self,
        auto_mod: Any,
        *,
        hwnd: int | None,
        title_contains: str | None,
        settle_ms: int,
    ) -> dict[str, Any]:
        if settle_ms > 0:
            time.sleep(settle_ms / 1000.0)
        target = self._find_uia_window(auto_mod, hwnd=hwnd, title_contains=title_contains)
        if target is None and hasattr(auto_mod, "GetForegroundControl"):
            with contextlib.suppress(Exception):
                target = auto_mod.GetForegroundControl()
        if target is None:
            return {"window_title": None, "hwnd": hwnd, "element_count": 0, "elements": []}
        elems, visited, truncated = self._collect_uia_elements(
            target,
            max_depth=self._tcfg.gui_state_max_depth,
            max_elements=40,
            include_containers=False,
        )
        return {
            "window_title": (getattr(target, "Name", None) or "")[:160],
            "hwnd": int(getattr(target, "NativeWindowHandle", 0) or 0) or hwnd,
            "element_count": len(elems),
            "visited_nodes": visited,
            "truncated": truncated,
            "elements": elems,
        }

    def _gui_action(self, args: dict[str, Any]) -> ToolOutput:
        import uiautomation as auto

        _ensure_dpi_aware()
        raw_steps = args.get("steps")
        default_hwnd = int(args["hwnd"]) if args.get("hwnd") is not None else None
        default_title = str(args.get("title_contains") or "").strip() or None
        return_state = bool(args.get("return_state", False))
        settle_ms = max(0, min(int(args.get("settle_ms") if args.get("settle_ms") is not None else 250), 3000))

        with auto.UIAutomationInitializerInThread():
            if isinstance(raw_steps, list) and raw_steps:
                t0 = time.perf_counter()
                steps = [s for s in raw_steps[:20] if isinstance(s, dict)]
                if not steps:
                    return ToolOutput({"ok": False, "error": "steps list cannot be empty"}, is_error=True)
                stop_on_error = bool(args.get("stop_on_error", True))
                results: list[dict[str, Any]] = []
                stopped_early = False
                last_hwnd = default_hwnd
                for idx, step in enumerate(steps, 1):
                    st0 = time.perf_counter()
                    if step.get("hwnd") is not None:
                        last_hwnd = int(step["hwnd"])
                    try:
                        res = self._execute_single_gui_step(
                            auto,
                            step,
                            default_hwnd=last_hwnd,
                            default_title=default_title,
                        )
                    except Exception as exc:
                        res = {"ok": False, "action": str(step.get("action") or ""), "error": f"{type(exc).__name__}: {exc}"}
                    res_entry = {
                        "index": idx,
                        "elapsed_ms": round((time.perf_counter() - st0) * 1000.0, 2),
                        **res,
                    }
                    results.append(res_entry)
                    if not res_entry.get("ok") and stop_on_error:
                        stopped_early = idx < len(steps)
                        break

                not_executed = [
                    {"index": i, "action": str(steps[i - 1].get("action") or "")}
                    for i in range(len(results) + 1, len(steps) + 1)
                ]
                all_ok = all(bool(r.get("ok")) for r in results) and not not_executed
                payload: dict[str, Any] = {
                    "ok": all_ok,
                    "batch": True,
                    "total_steps": len(steps),
                    "executed_count": len(results),
                    "stopped_early": stopped_early,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "results": results,
                    "not_executed": not_executed,
                }
                if return_state:
                    payload["post_state"] = self._capture_post_action_state(
                        auto,
                        hwnd=last_hwnd,
                        title_contains=default_title,
                        settle_ms=settle_ms,
                    )
                return ToolOutput(payload, is_error=not all_ok)

            res = self._execute_single_gui_step(
                auto,
                args,
                default_hwnd=default_hwnd,
                default_title=default_title,
            )
            if return_state:
                res["post_state"] = self._capture_post_action_state(
                    auto,
                    hwnd=default_hwnd,
                    title_contains=default_title,
                    settle_ms=settle_ms,
                )
            return ToolOutput(res, is_error=not bool(res.get("ok")))
