"""Pipeline 2026-11-28a: a silence probe whose whole reply is a held
end_conversation call is asked again, and gives its beat back if nobody speaks.

S4A sim, 2026-11-28 (s_1795890625_7658f9): at 436.6 s the t4 probe went to
Dan, his whole reply was end_conversation (held, 162 s before the ceiling),
and the room said nothing until the participant spoke 8 s later. t4 stayed
recorded as fired, and its note was paired with Dan's answer to another
question. A routed turn has asked the member again since issue #181
(test_room_held_end_reply.py); the probe did not.
"""
from __future__ import annotations

import asyncio

from test_room_member_reconnect import (  # noqa: E402
    Room, created, in_a_loop, reply, until,
)
from test_room_held_end_reply import _asks, _last_interaction, end_call


async def _probe_until_asked(h, commits):
    await h.participant("We need a date for the rollout before we leave today.")
    # Routed by the turn it ended, long since: the probe is for the silence
    # after it.
    h.runner._take_unrouted()
    probe = asyncio.ensure_future(h.runner._probe_room())
    await until(lambda: commits)
    await until(lambda: (h.room.last_grant or {}).get("via") == "commit")
    return probe


@in_a_loop
async def test_a_probe_that_was_only_a_held_end_call_is_asked_again(monkeypatch):
    h = await Room(monkeypatch).open()
    try:
        _last_interaction(h, ago=250)
        commits = []

        def on_commit(ws, f):
            commits.append(ws)
            return [created(f"P{len(commits)}")]
        h.gateway.on_commit = on_commit
        probe = await _probe_until_asked(h, commits)
        ws = commits[0]
        before = _asks(ws) + len(commits)
        ws.feed(end_call("P1", "call_E1"))
        await until(lambda: _asks(ws) + len(commits) > before)
        await until(lambda: h.of("held_call_reply"))
        ws.feed(reply("P2", "Then that is settled. I will write it up."))
        await asyncio.wait_for(probe, 10)
    finally:
        await h.close()
    (fired,) = h.of("trigger_fired")
    assert fired["probing"] is True
    (asked,) = h.of("held_call_reply")
    assert asked["requested"] is True and asked["probing"] is True and asked["room"] is True
    (said,) = h.of("assistant_turn")
    assert said["text"] == "Then that is settled. I will write it up."
    assert said["agent_id"] == asked["agent_id"]
    # The beat was spoken after all: it stands as fired.
    assert not h.of("trigger_undelivered")
    assert not h.of("group_turn_timeout")


@in_a_loop
async def test_a_probe_nobody_spoke_gives_its_beat_back(monkeypatch):
    h = await Room(monkeypatch).open()
    try:
        _last_interaction(h, ago=250)
        commits = []

        def on_commit(ws, f):
            commits.append(ws)
            return [created(f"P{len(commits)}")]
        h.gateway.on_commit = on_commit
        idx = h.runner._trigger_idx
        probe = await _probe_until_asked(h, commits)
        ws = commits[0]
        before = _asks(ws) + len(commits)
        ws.feed(end_call("P1", "call_E1"))
        await until(lambda: _asks(ws) + len(commits) > before)
        await until(lambda: h.of("held_call_reply"))
        ws.feed(end_call("P2", "call_E2"))
        await asyncio.wait_for(probe, 10)
        # Offered again by the next probe, and paired with nothing meanwhile.
        assert h.runner._trigger_idx == idx
        assert h.runner._pending_direction is None
    finally:
        await h.close()
    assert len(h.of("held_call_reply")) == 1
    (fired,) = h.of("trigger_fired")
    (back,) = h.of("trigger_undelivered")
    assert back["trigger_id"] == fired["trigger_id"]
    assert back["reason"] == "held_end_silent" and back["probing"] is True
    assert not h.of("assistant_turn")
