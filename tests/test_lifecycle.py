from __future__ import annotations

import pytest

from win_mcp_guard.approval import ApprovalStore
from win_mcp_guard.mcp_server import RateLimiter
from tests.platform.app import FakeClock, GuardHarness

pytestmark = pytest.mark.core


def test_approval_expiry_uses_clock():
    clock = FakeClock()
    store = ApprovalStore(ttl_s=5, clock=clock)
    ticket = store.request(session_id="s", workspace="w", tool="x", arguments={}, risk="safe", reason="x")
    clock.advance(6)
    with pytest.raises(TimeoutError):
        store.resolve(ticket.approval_id, approve=True)


def test_rate_limiter_uses_clock():
    clock = FakeClock()
    limiter = RateLimiter(2, 3, 10, clock=clock)
    assert limiter.check("k") == 0
    assert limiter.check("k") == 0
    assert limiter.check("k") > 0
    clock.advance(61)
    assert limiter.check("k") == 0


async def test_session_expiry_clears_jobs(tmp_path):
    clock = FakeClock()
    async with GuardHarness(tmp_path, clock=clock) as h:
        old = h.runtime.get_session("old")
        assert old.session_id == "old"
        cleared: list[str] = []
        h.runtime.jobs.clear_session = lambda sid: cleared.append(sid)  # type: ignore[method-assign]
        clock.advance(h.config.agent.session_idle_timeout_s + 1)
        h.runtime.get_session("new")
        assert "old" in cleared
        assert h.session_id in cleared
