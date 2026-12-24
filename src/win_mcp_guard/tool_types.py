from __future__ import annotations

import contextvars
import io
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_BLOCKED_ENV_EXACT = frozenset({"CLOUDFLARE_TUNNEL_TOKEN"})
_BLOCKED_ENV_PREFIXES = ("WIN_MCP_GUARD_", "LOCAL_SHELL_MCP_", "DOCKER_")
_CLEAN_ENV_CACHE: dict[str, str] | None = None

# Request-scoped MCP session isolation (set by mcp_server, read by toolset/native_tools)
CURRENT_SESSION_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "wmg_session_id", default=None
)
CURRENT_SESSION_WORKSPACE: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "wmg_session_workspace", default=None
)


@dataclass
class ToolOutput:
    data: dict[str, Any]
    images: list[tuple[bytes, str]] = field(default_factory=list)
    is_error: bool = False


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    if sys.platform != "win32":
        return {"start_new_session": True}
    kwargs: dict[str, Any] = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    si_cls = getattr(subprocess, "STARTUPINFO", None)
    if si_cls is not None:
        si = si_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


def invalidate_subprocess_env_cache() -> None:
    global _CLEAN_ENV_CACHE
    _CLEAN_ENV_CACHE = None


def _clean_subprocess_env() -> dict[str, str]:
    global _CLEAN_ENV_CACHE
    if _CLEAN_ENV_CACHE is None:
        env: dict[str, str] = {}
        for k, v in os.environ.items():
            uk = k.upper()
            if uk in _BLOCKED_ENV_EXACT or any(uk.startswith(p) for p in _BLOCKED_ENV_PREFIXES):
                continue
            env[k] = v
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        _CLEAN_ENV_CACHE = env
    return dict(_CLEAN_ENV_CACHE)


def _encode_image_for_llm(
    raw_or_img: Any,
    *,
    max_side: int = 1280,
    fmt: str = "jpeg",
    quality: int = 75,
) -> tuple[bytes, str]:
    from PIL import Image

    img = raw_or_img if isinstance(raw_or_img, Image.Image) else Image.open(io.BytesIO(raw_or_img))
    img.load()
    if max_side > 0 and max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    norm_fmt = (fmt or "jpeg").lower()
    if norm_fmt == "webp":
        img.convert("RGB").save(buf, format="WEBP", quality=quality, method=4)
        return buf.getvalue(), "image/webp"
    if norm_fmt == "jpeg":
        img.convert("RGB").save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
        return buf.getvalue(), "image/jpeg"
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), "image/png"
