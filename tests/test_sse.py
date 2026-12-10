from __future__ import annotations

import pytest

from win_mcp_guard.sse import SseHub

pytestmark = pytest.mark.core


def test_sse_history_has_one_entry_per_publish_and_filters_sessions():
    hub = SseHub()
    assert hub.publish("audit_event", {"event": {"session": "a"}, "text": "one"}, "a") == 1
    assert hub.publish("audit_event", {"event": {"session": "a"}, "text": "two"}, "a") == 2
    assert len(hub.history) == 2
    replay = hub.replay("a", last_id=1)
    assert [item[2] for item in replay] == [2]
    assert hub.replay("a", last_id=1)[0][0] == "audit_event"
    assert hub.replay("other", last_id=0) == []
