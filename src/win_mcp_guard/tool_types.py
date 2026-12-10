from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, data: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data or {}


@dataclass
class ToolOutput:
    data: dict[str, Any]
    images: list[tuple[bytes, str]] = field(default_factory=list)
    is_error: bool = False


def ok(data: dict[str, Any], images: list[tuple[bytes, str]] | None = None) -> ToolOutput:
    return ToolOutput({"ok": True, **data}, images or [])


def err(code: str, message: str, **extra: Any) -> ToolOutput:
    return ToolOutput({"ok": False, "code": code, "error": message, **extra}, is_error=True)


def as_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 2_147_483_647) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ToolError("INVALID_ARGUMENT", "expected an integer") from exc
    return max(minimum, min(maximum, parsed))


def as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if not isinstance(value, list):
        raise ToolError("INVALID_ARGUMENT", "expected a string array")
    return [str(item) for item in value if str(item).strip()]
