from __future__ import annotations

import json
from typing import Any

from starlette.responses import Response

try:
    import orjson as _orjson
except ImportError:
    _orjson = None  # type: ignore[assignment]

HAS_ORJSON: bool = _orjson is not None


def dumps_bytes(obj: Any) -> bytes:
    """Serialize *obj* to compact UTF-8 JSON bytes using orjson when available."""
    if _orjson is not None:
        try:
            return _orjson.dumps(obj)
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def dumps_str(obj: Any) -> str:
    """Serialize *obj* to compact JSON str using orjson when available."""
    if _orjson is not None:
        try:
            return _orjson.dumps(obj).decode("utf-8")
        except TypeError:
            pass
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def loads(data: bytes | bytearray | memoryview | str) -> Any:
    """Parse JSON bytes or str using orjson when available."""
    if _orjson is not None:
        return _orjson.loads(data)
    if isinstance(data, memoryview):
        data = data.tobytes()
    return json.loads(data)


class FastJSONResponse(Response):
    """Starlette Response backed by orjson (compact UTF-8 bytes, zero stdlib overhead)."""

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return dumps_bytes(content)
