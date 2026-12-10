from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class PackResult:
    data: dict[str, Any]
    images: list[tuple[bytes, str]] = field(default_factory=list)
    is_error: bool = False
