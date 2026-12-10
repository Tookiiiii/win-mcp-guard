from __future__ import annotations

from fastapi import FastAPI, HTTPException, Request

from .console_api import _is_loopback, _valid_token
from .runtime import GuardRuntime


def mount_approval_routes(app: FastAPI, runtime: GuardRuntime) -> None:
    """Minimal local approval API used when the full console is disabled."""

    def require_local(request: Request) -> None:
        if not _is_loopback(request):
            raise HTTPException(status_code=403, detail="local approval API only")
        if not runtime.console_token_valid() or not _valid_token(request, runtime.local_ui_token):
            raise HTTPException(status_code=401, detail="invalid or expired local token")

    @app.get("/api/local/approvals")
    async def pending(request: Request):
        require_local(request)
        return {"ok": True, "pending": runtime.approvals.pending()}

    @app.post("/api/local/approvals/{approval_id}")
    async def resolve(approval_id: str, request: Request):
        require_local(request)
        body = await request.json() if (await request.body()) else {}
        outcome = str(body.get("outcome") or "deny").lower()
        approve = outcome in {"allow_once", "allow_session", "allow_dir_session", "approve", "allow"}
        try:
            ticket = runtime.approvals.resolve(
                approval_id,
                approve=approve,
                confirm=str(body.get("confirm") or ""),
                decided_by="local_api",
                comment=str(body.get("comment") or ""),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="approval not found") from exc
        except TimeoutError as exc:
            raise HTTPException(status_code=410, detail="approval expired") from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        runtime.event_bus.emit(
            kind="approval",
            tool=ticket.tool,
            outcome=ticket.decision,
            risk=ticket.risk,
            summary=ticket.reason,
            detail=approval_id,
            session=ticket.session_id,
        )
        return {"ok": True, "approval_id": approval_id, "outcome": ticket.decision}
