from __future__ import annotations

import asyncio

from .runtime import GuardRuntime


def command_wait_deadline(runtime: GuardRuntime, tool: str) -> float | None:
    if tool != "run_command":
        return None
    return runtime.clock.monotonic() + min(runtime.config.agent.command_timeout_s, 45)


async def wait_for_decision(
    runtime: GuardRuntime, approval_id: str, timeout_s: float, *, command_deadline: float | None = None,
) -> str:
    """Wait briefly for an interactive approval, then fall back to a ticket."""
    if command_deadline is not None:
        timeout_s = min(timeout_s, command_deadline - runtime.clock.monotonic())
    if timeout_s <= 0:
        return "pending"
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while loop.time() < deadline:
        ticket = runtime.approvals.get(approval_id)
        if ticket is None:
            return "missing"
        if ticket.decision == "approved":
            return "approved" if runtime.approvals.consume_ticket(approval_id) else "missing"
        if ticket.decision in {"denied", "expired"}:
            return ticket.decision
        await asyncio.sleep(min(0.2, max(0.0, deadline - loop.time())))
    return "pending"
