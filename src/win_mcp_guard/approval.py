from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from .clock import Clock, SYSTEM_CLOCK


_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def stable_hash(value: Any) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        text = str(value)
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def clean_preview(value: Any, limit: int = 8000) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    text = _CONTROL_RE.sub("", text)
    return text[:limit]


@dataclass
class ApprovalTicket:
    approval_id: str
    session_id: str
    workspace: str
    tool: str
    args_hash: str
    risk: str
    reason: str
    preview: str
    created_at: float
    expires_at: float
    decision: str = "pending"
    decided_by: str = ""
    comment: str = ""

    def is_expired(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return current >= self.expires_at

    @property
    def expired(self) -> bool:
        return self.is_expired()

    def to_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "session_id": self.session_id,
            "workspace": self.workspace,
            "tool": self.tool,
            "args_hash": self.args_hash,
            "risk": self.risk,
            "reason": self.reason,
            "preview": self.preview,
            "created_at": self.created_at,
            "expires_at": time.time() + max(0.0, self.expires_at - time.monotonic()),
            "decision": self.decision,
            "decided_by": self.decided_by,
            "comment": self.comment,
        }


class ApprovalStore:
    def __init__(self, ttl_s: int = 120, *, clock: Clock = SYSTEM_CLOCK):
        self.ttl_s = max(1, int(ttl_s))
        self.clock = clock
        self._lock = threading.RLock()
        self._tickets: dict[str, ApprovalTicket] = {}
        self._approved: dict[tuple[str, str, str, str], ApprovalTicket] = {}

    def _prune_locked(self) -> None:
        now = self.clock.monotonic()
        for key, ticket in list(self._tickets.items()):
            if ticket.is_expired(now) and ticket.decision == "pending":
                ticket.decision = "expired"
            if ticket.is_expired(now) and ticket.decision != "pending":
                # Keep decided tickets briefly for UI; approved grants are consumed on use.
                if now - ticket.expires_at > 300:
                    self._tickets.pop(key, None)
        for key, ticket in list(self._approved.items()):
            if ticket.is_expired(now):
                self._approved.pop(key, None)

    def request(
        self,
        *,
        session_id: str,
        workspace: str,
        tool: str,
        arguments: dict[str, Any] | None,
        risk: str,
        reason: str,
        preview: Any = None,
    ) -> ApprovalTicket:
        args_hash = stable_hash(arguments or {})
        with self._lock:
            self._prune_locked()
            for ticket in self._tickets.values():
                if (
                    ticket.decision == "pending"
                    and ticket.session_id == session_id
                    and ticket.workspace == workspace
                    and ticket.tool == tool
                    and ticket.args_hash == args_hash
                ):
                    return ticket
            ticket = ApprovalTicket(
                approval_id="approval-" + secrets.token_hex(8),
                session_id=session_id,
                workspace=workspace,
                tool=tool,
                args_hash=args_hash,
                risk=risk,
                reason=clean_preview(reason, 2000),
                preview=clean_preview(preview if preview is not None else arguments),
                created_at=time.time(),
                expires_at=self.clock.monotonic() + self.ttl_s,
            )
            self._tickets[ticket.approval_id] = ticket
            return ticket

    def get(self, approval_id: str) -> ApprovalTicket | None:
        with self._lock:
            self._prune_locked()
            return self._tickets.get(approval_id)

    def pending(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked()
            return [
                ticket.to_dict()
                for ticket in self._tickets.values()
                if ticket.decision == "pending" and (session_id is None or ticket.session_id == session_id)
            ]

    def resolve(
        self,
        approval_id: str,
        *,
        approve: bool,
        confirm: str = "",
        decided_by: str = "local-console",
        comment: str = "",
    ) -> ApprovalTicket:
        with self._lock:
            self._prune_locked()
            ticket = self._tickets.get(approval_id)
            if ticket is None:
                raise KeyError("approval not found")
            if ticket.is_expired(self.clock.monotonic()):
                ticket.decision = "expired"
                raise TimeoutError("approval expired")
            if ticket.decision != "pending":
                raise RuntimeError("approval already decided")
            if approve and ticket.risk in {"high", "critical"} and confirm.strip().upper() != "CONFIRM":
                raise ValueError('high-risk approval requires confirm="CONFIRM"')
            ticket.decision = "approved" if approve else "denied"
            ticket.decided_by = decided_by
            ticket.comment = clean_preview(comment, 2000)
            if approve:
                key = (ticket.session_id, ticket.workspace, ticket.tool, ticket.args_hash)
                self._approved[key] = ticket
            return ticket

    def consume_ticket(self, approval_id: str) -> bool:
        with self._lock:
            ticket = self._tickets.pop(approval_id, None)
            if ticket is None or ticket.decision != "approved":
                return False
            for key, approved in list(self._approved.items()):
                if approved.approval_id == approval_id:
                    self._approved.pop(key, None)
            return True

    def consume_match(
        self,
        *,
        session_id: str,
        workspace: str,
        tool: str,
        arguments: dict[str, Any] | None,
    ) -> bool:
        key = (session_id, workspace, tool, stable_hash(arguments or {}))
        with self._lock:
            self._prune_locked()
            ticket = self._approved.get(key)
            if ticket is None or ticket.decision != "approved" or ticket.is_expired(self.clock.monotonic()):
                return False
            self._approved.pop(key, None)
            self._tickets.pop(ticket.approval_id, None)
            return True

    def clear_all(self) -> None:
        with self._lock:
            self._tickets.clear()
            self._approved.clear()

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            for key, ticket in list(self._tickets.items()):
                if ticket.session_id == session_id:
                    self._tickets.pop(key, None)
            for key in list(self._approved):
                if key[0] == session_id:
                    self._approved.pop(key, None)
