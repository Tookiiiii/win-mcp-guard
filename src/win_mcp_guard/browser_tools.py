from __future__ import annotations

import asyncio
import contextlib
import io
import re
import time
from typing import Any

from .tool_types import CURRENT_SESSION_ID, ToolOutput, _encode_image_for_llm

_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")


def _scope_browser_key(owner_id: str | None, sid: str) -> str:
    clean_sid = str(sid or "default").strip() or "default"
    if ":" in clean_sid:
        raise ValueError("browser session_id cannot contain ':'")
    oid = (owner_id or "").strip()
    return f"{oid}::{clean_sid}" if oid else clean_sid


def _can_passthrough_jpeg(raw_shot: bytes, *, max_side: int) -> bool:
    """Check JPEG header dimensions without decoding pixels to allow zero-reencode passthrough."""
    if max_side <= 0:
        return True
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_shot)) as img:
            return (img.format or "").upper() == "JPEG" and max(img.size) <= max_side
    except Exception:
        return False


class BrowserToolsMixin:
    """Isolated Playwright Chromium sessions with optional persistent work profiles."""

    _config: Any
    _tcfg: Any
    _pw_lock: asyncio.Lock
    _pw_manager: Any
    _pw_browsers: dict[bool, Any]
    _pw_persistent_contexts: dict[str, Any]
    _pw_pages: dict[str, Any]
    _pw_last_used: float

    async def _ensure_pw_manager(self) -> Any:
        from playwright.async_api import async_playwright

        if self._pw_manager is None:
            self._pw_manager = await async_playwright().start()
        return self._pw_manager

    async def _ensure_browser(self, *, headless: bool = True) -> Any:
        async with self._pw_lock:
            mgr = await self._ensure_pw_manager()
            existing = self._pw_browsers.get(headless)
            if existing is not None:
                try:
                    if existing.is_connected():
                        return existing
                except Exception:
                    pass
                self._pw_browsers.pop(headless, None)
            browser = await mgr.chromium.launch(headless=headless)
            self._pw_browsers[headless] = browser
            return browser

    def _default_viewport(self) -> dict[str, int]:
        """Size browser viewport within image.max_side so default JPEG screenshots hit zero-reencode passthrough."""
        icfg = getattr(self._tcfg, "image", None)
        max_side = int(getattr(icfg, "max_side", 1280) or 1280)
        width = min(1280, max_side) if max_side > 0 else 1280
        width = max(800, width)
        height = max(600, int(round(width * 0.625)))
        if max_side > 0 and height > max_side:
            height = max_side
        return {"width": width, "height": height}

    async def _ensure_persistent_profile_context(self, profile_name: str, *, headless: bool = True) -> Any:
        if (
            not _PROFILE_NAME_RE.fullmatch(profile_name)
            or ".." in profile_name
            or profile_name in {".", ".."}
        ):
            raise ValueError("profile must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$ and cannot contain '..'")
        key = f"{profile_name}:{headless}"
        async with self._pw_lock:
            # Close any conflicting context using the same profile directory with a different headless flag
            for other_key, other_ctx in list(self._pw_persistent_contexts.items()):
                if other_key.startswith(f"{profile_name}:") and other_key != key:
                    self._pw_persistent_contexts.pop(other_key, None)
                    for sid, pg in list(self._pw_pages.items()):
                        if pg.context is other_ctx:
                            self._pw_pages.pop(sid, None)
                    with contextlib.suppress(Exception):
                        await other_ctx.close()

            existing = self._pw_persistent_contexts.get(key)
            if existing is not None:
                try:
                    _ = existing.pages  # Verify context still alive
                    return existing
                except Exception:
                    self._pw_persistent_contexts.pop(key, None)
            mgr = await self._ensure_pw_manager()
            base_root = self._config.resolve_local_path(self._tcfg.browser_profiles_dir).resolve()
            prof_root = (base_root / profile_name).resolve()
            try:
                prof_root.relative_to(base_root)
            except ValueError as exc:
                raise ValueError("profile directory escapes browser_profiles_dir") from exc
            prof_root.mkdir(parents=True, exist_ok=True)
            ctx = await mgr.chromium.launch_persistent_context(
                user_data_dir=str(prof_root),
                headless=headless,
                viewport=self._default_viewport(),
            )
            self._pw_persistent_contexts[key] = ctx
            return ctx

    async def _browser_open(self, args: dict[str, Any]) -> ToolOutput:
        url = str(args.get("url") or "").strip()
        if not url:
            return ToolOutput({"ok": False, "error": "url is required"}, is_error=True)
        sid = str(args.get("session_id") or "default")
        page_key = _scope_browser_key(CURRENT_SESSION_ID.get(), sid)
        headless = bool(args.get("headless", True))
        wait_until = str(args.get("wait_until") or "domcontentloaded")
        profile = str(args.get("profile") or "").strip() or None

        prev_page = self._pw_pages.get(page_key)
        page = prev_page
        if page is not None:
            try:
                if page.is_closed():
                    page = None
                elif page.context.browser is not None and not page.context.browser.is_connected():
                    page = None
            except Exception:
                page = None

        if page is None or profile is not None:
            if profile is not None:
                ctx = await self._ensure_persistent_profile_context(profile, headless=headless)
                claimed_ids = {id(p) for k, p in self._pw_pages.items() if k != page_key}
                if page is not None and page.context is ctx and not page.is_closed():
                    new_page = page
                else:
                    reusable = next(
                        (
                            p
                            for p in ctx.pages
                            if id(p) not in claimed_ids
                            and not p.is_closed()
                            and p.url in ("", "about:blank")
                        ),
                        None,
                    )
                    new_page = reusable if reusable is not None else await ctx.new_page()
            else:
                browser = await self._ensure_browser(headless=headless)
                ctx = await browser.new_context(viewport=self._default_viewport())
                new_page = await ctx.new_page()
            self._pw_pages[page_key] = new_page
            # Clean up any displaced ephemeral (non-persistent) context to prevent Chromium memory leaks
            if prev_page is not None and prev_page is not new_page:
                with contextlib.suppress(Exception):
                    prev_ctx = prev_page.context
                    if (
                        prev_ctx is not new_page.context
                        and prev_ctx not in self._pw_persistent_contexts.values()
                        and not any(p.context is prev_ctx for p in self._pw_pages.values())
                    ):
                        await prev_ctx.close()
            page = new_page

        await page.goto(url, wait_until=wait_until, timeout=30_000)
        return ToolOutput({
            "ok": True,
            "session_id": sid,
            "profile": profile,
            "headless": headless,
            "url": page.url,
            "title": await page.title(),
        })

    async def _browser_snapshot(self, args: dict[str, Any]) -> ToolOutput:
        self._pw_last_used = time.monotonic()
        sid = str(args.get("session_id") or "default")
        page = self._pw_pages.get(_scope_browser_key(CURRENT_SESSION_ID.get(), sid))
        if page is None or page.is_closed():
            return ToolOutput(
                {"ok": False, "error": f"No active browser session '{sid}' (call browser_open first)"},
                is_error=True,
            )

        text = ""
        text_offset = max(0, int(args.get("text_offset") or 0))
        max_text_chars = max(200, min(int(args.get("max_text_chars") or self._tcfg.browser_text_max_chars), 50_000))
        total_text_chars = 0
        has_more_text = False
        next_text_offset: int | None = None
        if bool(args.get("include_text", True)):
            full_text = await page.inner_text("body")
            total_text_chars = len(full_text)
            text = full_text[text_offset : text_offset + max_text_chars]
            has_more_text = (text_offset + len(text)) < total_text_chars
            next_text_offset = (text_offset + len(text)) if has_more_text else None

        elements: list[dict[str, Any]] = []
        if bool(args.get("include_elements", True)):
            with contextlib.suppress(Exception):
                elements = await page.evaluate(
                    r"""() => {
                        const nodes = Array.from(document.querySelectorAll(
                            'a[href], button, input, textarea, select, [role="button"], [role="link"]'
                        ));
                        const out = [];
                        for (const el of nodes) {
                            if (out.length >= 60) break;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            const tag = el.tagName.toLowerCase();
                            const label = (el.innerText || el.value || el.placeholder || el.getAttribute('aria-label') || '').trim().slice(0, 80);
                            const escAttr = (v) => String(v)
                                .replace(/\\/g, '\\\\')
                                .replace(/"/g, '\\"')
                                .replace(/\r/g, '\\d ')
                                .replace(/\n/g, '\\a ');
                            let sel = tag;
                            if (el.id) sel = '#' + CSS.escape(el.id);
                            else if (el.getAttribute('name')) sel = `${tag}[name="${escAttr(el.getAttribute('name'))}"]`;
                            else if (el.getAttribute('aria-label')) sel = `${tag}[aria-label="${escAttr(el.getAttribute('aria-label'))}"]`;
                            else if (label && (tag === 'button' || tag === 'a')) sel = `${tag}:has-text("${escAttr(label.slice(0, 32))}")`;
                            out.push({ tag, type: el.type || null, text: label, selector: sel });
                        }
                        return out;
                    }"""
                )

        images: list[tuple[bytes, str]] = []
        want_shot = bool(args.get("screenshot", self._tcfg.browser_snapshot_default_screenshot))
        if want_shot:
            icfg = self._tcfg.image
            full_page = bool(args.get("full_page", False))
            if icfg.format == "jpeg":
                raw_shot = await page.screenshot(full_page=full_page, type="jpeg", quality=icfg.quality)
                if (
                    not full_page
                    and len(raw_shot) <= icfg.passthrough_max_bytes
                    and _can_passthrough_jpeg(raw_shot, max_side=icfg.max_side)
                ):
                    encoded, mime = raw_shot, "image/jpeg"
                else:
                    encoded, mime = await asyncio.to_thread(
                        _encode_image_for_llm,
                        raw_shot,
                        max_side=icfg.max_side,
                        fmt=icfg.format,
                        quality=icfg.quality,
                    )
            else:
                raw_shot = await page.screenshot(full_page=full_page, type="png")
                encoded, mime = await asyncio.to_thread(
                    _encode_image_for_llm,
                    raw_shot,
                    max_side=icfg.max_side,
                    fmt=icfg.format,
                    quality=icfg.quality,
                )
            images.append((encoded, mime))

        return ToolOutput(
            data={
                "ok": True,
                "session_id": sid,
                "url": page.url,
                "title": await page.title(),
                "text": text,
                "text_offset": text_offset,
                "total_text_chars": total_text_chars,
                "has_more_text": has_more_text,
                "next_text_offset": next_text_offset,
                "interactive_elements": elements,
            },
            images=images,
        )

    async def _browser_act(self, args: dict[str, Any]) -> ToolOutput:
        sid = str(args.get("session_id") or "default")
        page = self._pw_pages.get(_scope_browser_key(CURRENT_SESSION_ID.get(), sid))
        if page is None or page.is_closed():
            return ToolOutput({"ok": False, "error": f"No active browser session '{sid}'"}, is_error=True)

        action = str(args.get("action") or "")
        selector = str(args.get("selector") or "")
        if action == "click":
            await page.click(selector, timeout=15_000)
        elif action == "fill":
            await page.fill(selector, str(args.get("text") or ""), timeout=15_000)
        elif action == "press":
            if selector:
                await page.press(selector, str(args.get("key") or "Enter"), timeout=15_000)
            else:
                await page.keyboard.press(str(args.get("key") or "Enter"))
        elif action == "goto":
            await page.goto(str(args.get("url") or ""), wait_until="domcontentloaded", timeout=30_000)
        elif action == "wait":
            await page.wait_for_timeout(max(50, min(int(args.get("ms") or 1000), 15_000)))
        elif action == "scroll":
            await page.mouse.wheel(0, int(args.get("delta_y") or 500))
        else:
            return ToolOutput({"ok": False, "error": f"Unsupported browser action: {action}"}, is_error=True)

        return ToolOutput({"ok": True, "session_id": sid, "action": action, "url": page.url, "title": await page.title()})

    async def _close_page_key(self, page_key: str) -> None:
        page = self._pw_pages.pop(page_key, None)
        if page is not None and not page.is_closed():
            ctx = page.context
            is_persistent = ctx in self._pw_persistent_contexts.values()
            others_using_ctx = any(p.context is ctx and not p.is_closed() for p in self._pw_pages.values())
            with contextlib.suppress(Exception):
                if others_using_ctx:
                    await page.close()
                else:
                    if is_persistent:
                        for k, v in list(self._pw_persistent_contexts.items()):
                            if v is ctx:
                                self._pw_persistent_contexts.pop(k, None)
                    await ctx.close()

    async def clear_mcp_browser_session(self, session_id: str | None) -> int:
        """Close all browser tabs owned by a closed MCP session."""
        oid = (session_id or "").strip()
        if not oid:
            return 0
        prefix = f"{oid}::"
        keys = [k for k in list(self._pw_pages) if k.startswith(prefix)]
        for k in keys:
            await self._close_page_key(k)
        return len(keys)

    async def _browser_close(self, args: dict[str, Any]) -> ToolOutput:
        sid = str(args.get("session_id") or "default")
        owner_id = CURRENT_SESSION_ID.get()
        if sid == "*":
            if owner_id:
                await self.clear_mcp_browser_session(owner_id)
            else:
                # Only close unscoped tabs (keys without '::'); never kill another active MCP session's browser!
                unscoped_keys = [k for k in list(self._pw_pages) if "::" not in k]
                for k in unscoped_keys:
                    await self._close_page_key(k)
                if not self._pw_pages:
                    await self.close_browsers()
            return ToolOutput({"ok": True, "closed": "all"})
        await self._close_page_key(_scope_browser_key(owner_id, sid))
        return ToolOutput({"ok": True, "closed": sid})

    def is_browser_idle(self, idle_seconds: float) -> bool:
        if idle_seconds <= 0:
            return False
        has_active = bool(self._pw_pages or self._pw_browsers or self._pw_persistent_contexts or self._pw_manager)
        if not has_active or self._pw_last_used <= 0:
            return False
        return (time.monotonic() - self._pw_last_used) >= idle_seconds

    async def close_browsers(self) -> None:
        async with self._pw_lock:
            for page in list(self._pw_pages.values()):
                with contextlib.suppress(Exception):
                    if not page.is_closed():
                        await page.context.close()
            self._pw_pages.clear()
            for ctx in list(self._pw_persistent_contexts.values()):
                with contextlib.suppress(Exception):
                    await ctx.close()
            self._pw_persistent_contexts.clear()
            for br in list(self._pw_browsers.values()):
                with contextlib.suppress(Exception):
                    await br.close()
            self._pw_browsers.clear()
            if self._pw_manager is not None:
                with contextlib.suppress(Exception):
                    await self._pw_manager.stop()
                self._pw_manager = None
