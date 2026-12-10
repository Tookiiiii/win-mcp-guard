"""Optional browser pack: Playwright sessions, profiles, snapshots and actions.

The pack keeps Playwright lazy so the core install stays dependency-free. It supports
several named sessions and isolated persistent profiles, matching the upstream v0.4
browser surface while keeping all browser state inside the configured profile root.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import GuardConfig
from .packs import PackResult

_BROWSER_INSTALL_HINT = "pip install win-mcp-guard[browser]"
_VIEWPORT = {"width": 1440, "height": 960}
_SNAPSHOT_IMAGE_MAX_BYTES = 10 * 1024 * 1024
_SNAPSHOT_TEXT_LIMIT = 30_000
_SNAPSHOT_ELEMENT_LIMIT = 60
_ALLOWED_SCHEMES = ("http", "https", "about", "data")
_URL_DESCRIPTION = f"Absolute {'/'.join(_ALLOWED_SCHEMES)} URL."
_ACTIONS = ("click", "fill", "press", "goto", "wait", "scroll")
_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")
_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
_WAIT_UNTIL = frozenset({"load", "domcontentloaded", "networkidle", "commit"})


def browser_action(args: dict[str, Any]) -> str:
    return str(args.get("action") or args.get("Action") or "").strip().lower()


def browser_navigation_url(args: dict[str, Any]) -> str:
    url = str(args.get("url") or args.get("Url") or "").strip()
    if not url:
        raise ValueError("url is required")
    match = _SCHEME_RE.match(url)
    scheme = match.group(1).lower() if match else ""
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"browser navigation only allows {'/'.join(_ALLOWED_SCHEMES)} URLs")
    if scheme in {"http", "https"} and not urlsplit(url).hostname:
        raise ValueError("http and https URLs must include a host")
    return url


class BrowserToolset:
    """Owns named Playwright sessions and isolated persistent profiles."""

    def __init__(self, config: GuardConfig) -> None:
        self._config = config
        self._browser_cfg = config.browser
        self._enabled = bool(self._browser_cfg.enabled)
        self._timeout_ms = int(self._browser_cfg.navigation_timeout_s) * 1000
        self._playwright: Any = None
        self._browsers: dict[bool, Any] = {}
        self._persistent: dict[tuple[str, bool], Any] = {}
        self._pages: dict[str, Any] = {}
        self._profile_dirs: set[Path] = set()
        self._lock = asyncio.Lock()
        if self._enabled:
            try:
                import playwright  # noqa: F401
            except ImportError as exc:  # pragma: no cover - depends on install
                raise RuntimeError(
                    f"browser pack is enabled but Playwright is not installed; run `{_BROWSER_INSTALL_HINT}`"
                ) from exc

    # -- tool surface -----------------------------------------------------

    def tool_schemas(self) -> list[dict]:
        if not self._enabled:
            return []
        return [
            {
                "name": "browser_open",
                "description": "Open a URL in Playwright Chromium with an optional isolated persistent profile.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "url": {"type": "string", "description": _URL_DESCRIPTION},
                        "session_id": {"type": "string", "default": "default"},
                        "profile": {"type": "string", "description": "Optional profile name matching ^[A-Za-z0-9._-]{1,48}$."},
                        "headless": {"type": "boolean", "default": True},
                        "wait_until": {"type": "string", "enum": sorted(_WAIT_UNTIL), "default": "domcontentloaded"},
                    },
                    "required": ["url"],
                },
            },
            {
                "name": "browser_snapshot",
                "description": "Capture page text, visible interactive CSS selectors, and an optional PNG screenshot.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "default": "default"},
                        "include_text": {"type": "boolean", "default": True},
                        "include_elements": {"type": "boolean", "default": True},
                        "screenshot": {"type": "boolean", "default": True},
                        "full_page": {"type": "boolean", "default": False},
                    },
                },
            },
            {
                "name": "browser_act",
                "description": "Click, fill, press, navigate, wait, or scroll in an open browser session.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "session_id": {"type": "string", "default": "default"},
                        "action": {"type": "string", "enum": list(_ACTIONS)},
                        "selector": {"type": "string"},
                        "text": {"type": "string"},
                        "key": {"type": "string"},
                        "url": {"type": "string", "description": f"Required for goto. {_URL_DESCRIPTION}"},
                        "ms": {"type": "integer", "default": 1000},
                        "delta_y": {"type": "integer", "default": 500},
                    },
                    "required": ["action"],
                },
            },
            {
                "name": "browser_close",
                "description": "Close one browser session, or all sessions when session_id='*'.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"session_id": {"type": "string", "default": "default"}},
                },
            },
        ]

    async def call(self, name: str, arguments: dict, session_id: str | None = None) -> PackResult:
        handlers = {
            "browser_open": self._open,
            "browser_snapshot": self._snapshot,
            "browser_act": self._act,
            "browser_close": self._close,
        }
        handler = handlers.get(name)
        if handler is None or not self._enabled:
            return PackResult(data={"ok": False, "error": f"tool not available: {name}"}, is_error=True)
        args = arguments or {}
        try:
            return await handler(args)
        except Exception as exc:  # Playwright surfaces many exception types
            return PackResult(data={"ok": False, "error": f"{type(exc).__name__}: {exc}"}, is_error=True)

    async def close(self) -> None:
        await self._close_all()

    # -- Playwright lifecycle --------------------------------------------

    async def _ensure_manager(self) -> Any:
        if self._playwright is None:
            from playwright.async_api import async_playwright

            self._playwright = await async_playwright().start()
        return self._playwright

    async def _ensure_browser(self, *, headless: bool) -> Any:
        async with self._lock:
            manager = await self._ensure_manager()
            existing = self._browsers.get(headless)
            if existing is not None:
                try:
                    if existing.is_connected():
                        return existing
                except Exception:
                    pass
                self._browsers.pop(headless, None)
            browser = await manager.chromium.launch(headless=headless)
            self._browsers[headless] = browser
            return browser

    async def _ensure_persistent_context(self, profile: str, *, headless: bool) -> Any:
        if not _PROFILE_NAME_RE.fullmatch(profile):
            raise ValueError("profile must match ^[A-Za-z0-9._-]{1,48}$")
        key = (profile, headless)
        async with self._lock:
            for other_key, other_ctx in list(self._persistent.items()):
                if other_key[0] == profile and other_key != key:
                    self._persistent.pop(other_key, None)
                    for sid, page in list(self._pages.items()):
                        if page.context is other_ctx:
                            self._pages.pop(sid, None)
                    with contextlib.suppress(Exception):
                        await other_ctx.close()
            existing = self._persistent.get(key)
            if existing is not None:
                try:
                    _ = existing.pages
                    return existing
                except Exception:
                    self._persistent.pop(key, None)
            manager = await self._ensure_manager()
            root = Path(self._browser_cfg.profiles_dir or "state/browser_profiles")
            if not root.is_absolute():
                root = Path(self._config.base_dir) / root
            profile_dir = (root / profile).resolve(strict=False)
            profile_dir.mkdir(parents=True, exist_ok=True)
            self._profile_dirs.add(profile_dir)
            context = await manager.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=headless,
                viewport=dict(_VIEWPORT),
                accept_downloads=False,
            )
            self._persistent[key] = context
            return context

    def _page_for(self, session_id: str) -> Any:
        page = self._pages.get(session_id)
        if page is None:
            return None
        try:
            if page.is_closed():
                self._pages.pop(session_id, None)
                return None
        except Exception:
            self._pages.pop(session_id, None)
            return None
        return page

    # -- handlers ---------------------------------------------------------

    async def _open(self, args: dict) -> PackResult:
        url = browser_navigation_url(args)
        sid = str(args.get("session_id") or args.get("SessionId") or "default").strip() or "default"
        profile = str(args.get("profile") or args.get("Profile") or "").strip() or None
        headless = _as_bool(args.get("headless", args.get("Headless", True)))
        wait_until = str(args.get("wait_until") or args.get("WaitUntil") or "domcontentloaded").lower()
        if wait_until not in _WAIT_UNTIL:
            wait_until = "domcontentloaded"
        page = None if profile is not None else self._page_for(sid)
        if page is None:
            if profile is not None:
                context = await self._ensure_persistent_context(profile, headless=headless)
                pages = [item for item in context.pages if not item.is_closed()]
                page = pages[0] if pages else await context.new_page()
            else:
                browser = await self._ensure_browser(headless=headless)
                context = await browser.new_context(viewport=dict(_VIEWPORT))
                page = await context.new_page()
            self._pages[sid] = page
        page.set_default_timeout(self._timeout_ms)
        page.set_default_navigation_timeout(self._timeout_ms)
        response = await page.goto(url, wait_until=wait_until, timeout=self._timeout_ms)
        return PackResult(
            data={
                "ok": True,
                "session_id": sid,
                "profile": profile,
                "headless": headless,
                "url": page.url,
                "title": await page.title(),
                "status": response.status if response is not None else None,
            }
        )

    async def _snapshot(self, args: dict) -> PackResult:
        sid = str(args.get("session_id") or args.get("SessionId") or "default").strip() or "default"
        page = self._page_for(sid)
        if page is None:
            return PackResult(data={"ok": False, "error": f"No active browser session '{sid}' (call browser_open first)"}, is_error=True)
        text = ""
        if _as_bool(args.get("include_text", args.get("IncludeText", True))):
            text = str(await page.inner_text("body"))[:_SNAPSHOT_TEXT_LIMIT]
        elements: list[dict[str, Any]] = []
        if _as_bool(args.get("include_elements", args.get("IncludeElements", True))):
            with contextlib.suppress(Exception):
                elements = await page.evaluate(
                    """() => {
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
                            let sel = tag;
                            if (el.id) sel = '#' + CSS.escape(el.id);
                            else if (el.getAttribute('name')) sel = `${tag}[name="${el.getAttribute('name')}"]`;
                            else if (el.getAttribute('aria-label')) sel = `${tag}[aria-label="${el.getAttribute('aria-label')}"]`;
                            else if (label && (tag === 'button' || tag === 'a')) sel = `${tag}:has-text("${label.slice(0, 32).replace(/"/g, '\\"')}")`;
                            out.push({ tag, type: el.type || null, text: label, selector: sel });
                        }
                        return out;
                    }"""
                )
        images: list[tuple[bytes, str]] = []
        image_note = ""
        if _as_bool(args.get("screenshot", args.get("Screenshot", True))):
            try:
                png = await page.screenshot(
                    full_page=_as_bool(args.get("full_page", args.get("FullPage", False))),
                    type="png",
                    timeout=self._timeout_ms,
                )
            except Exception as exc:
                image_note = f"screenshot failed: {type(exc).__name__}: {exc}"
            else:
                if len(png) > _SNAPSHOT_IMAGE_MAX_BYTES:
                    image_note = f"screenshot skipped: {len(png)} bytes exceeds the 10 MB limit"
                else:
                    images.append((png, "image/png"))
        data: dict[str, Any] = {
            "ok": True,
            "session_id": sid,
            "url": page.url,
            "title": await page.title(),
            "text": text,
            "interactive_elements": elements,
            "image_included": bool(images),
        }
        if image_note:
            data["image_note"] = image_note
        return PackResult(data=data, images=images)

    async def _act(self, args: dict) -> PackResult:
        sid = str(args.get("session_id") or args.get("SessionId") or "default").strip() or "default"
        page = self._page_for(sid)
        if page is None:
            return PackResult(data={"ok": False, "error": f"No active browser session '{sid}'"}, is_error=True)
        action = browser_action(args)
        selector = str(args.get("selector") or args.get("Selector") or "").strip()
        text = str(args.get("text") or args.get("Text") or "")
        if action in {"click", "fill"} and not selector:
            raise ValueError("selector is required")
        if action == "click":
            await page.click(selector, timeout=15_000)
        elif action == "fill":
            await page.fill(selector, text, timeout=15_000)
        elif action == "press":
            key = str(args.get("key") or args.get("Key") or "Enter")
            if selector:
                await page.press(selector, key, timeout=15_000)
            else:
                await page.keyboard.press(key)
        elif action == "goto":
            url = browser_navigation_url(args)
            await page.goto(url, wait_until="domcontentloaded", timeout=self._timeout_ms)
        elif action == "wait":
            await page.wait_for_timeout(max(50, min(_as_int(args.get("ms"), 1000), 15_000)))
        elif action == "scroll":
            delta = _as_int(args.get("delta_y", args.get("DeltaY")), 500)
            await page.mouse.wheel(0, max(-10_000, min(delta, 10_000)))
        else:
            raise ValueError(f"Unsupported browser action: {action}")
        return PackResult(
            data={
                "ok": True,
                "session_id": sid,
                "action": action,
                "url": page.url,
                "title": await page.title(),
            }
        )

    async def _close(self, args: dict) -> PackResult:
        sid = str(args.get("session_id") or args.get("SessionId") or "default").strip() or "default"
        if sid == "*":
            await self._close_all()
            return PackResult(data={"ok": True, "closed": "all"})
        page = self._pages.pop(sid, None)
        if page is not None and not page.is_closed():
            context = page.context
            for key, value in list(self._persistent.items()):
                if value is context:
                    self._persistent.pop(key, None)
            with contextlib.suppress(Exception):
                await context.close()
        return PackResult(data={"ok": True, "closed": sid})

    async def _close_all(self) -> None:
        async with self._lock:
            pages = list(self._pages.values())
            contexts = list(self._persistent.values())
            browsers = list(self._browsers.values())
            manager = self._playwright
            self._pages.clear()
            self._persistent.clear()
            self._browsers.clear()
            self._playwright = None
        for page in pages:
            with contextlib.suppress(Exception):
                if not page.is_closed():
                    await page.close()
        for context in contexts:
            with contextlib.suppress(Exception):
                await context.close()
        for browser in browsers:
            with contextlib.suppress(Exception):
                await browser.close()
        if manager is not None:
            with contextlib.suppress(Exception):
                await manager.stop()
        for profile_dir in list(self._profile_dirs):
            self._release_profile_lock(profile_dir)
        self._profile_dirs.clear()

    # -- helpers ----------------------------------------------------------

    @staticmethod
    def _release_profile_lock(profile_dir: Path) -> None:
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
            target = profile_dir / name
            try:
                if target.is_symlink() or target.is_file():
                    target.unlink()
            except OSError:
                pass


def _as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "no", "off", ""}
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default
