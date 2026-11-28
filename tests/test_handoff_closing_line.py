"""The closing line of a timeboxed conversation is not withdrawn (issue #321).

S1A, 2026-11-24 (session s_1795557356_2bfea9): Riley's minute was up at
60.1 s, the watchdog briefed the closing line and asked for it. The buffer
held ten seconds of room with 200 ms of noise over the voiced bar in it, so
the probe kept the buffer and its commit went out as a participant turn.
The transcriber wrote "[no speech]", the turn was suppressed, and the reply
its commit had started was withdrawn: the closing line. Nothing asked for it
again, so Riley stayed until the participant spoke, and the hand-off to Sam
came at 87.6 s.

Through the real cascade adapter, bridge and pump; no network.
"""
from __future__ import annotations

import asyncio
import time

from test_cascade_cancel import cascade_policy, pump  # noqa: F401  (fixture, helper)
from test_cascade_transcribe import (  # noqa: F401  (shared HTTP/TTS fixtures)
    Hearing, bridge, completed, config, until,
)
from test_participant_turn_integrity import LOUD, QUIET, in_a_loop, runner_for, send_ms


def _past_the_timebox(runner):
    """Riley's minute is up, her last line finished playing four seconds ago
    and the participant has said nothing since."""
    advanced = []

    async def _advance():
        advanced.append(runner.segment)
        return True
    runner._advance_segment = _advance

    async def _no():
        return False
    runner._at_ceiling = _no
    runner._trigger_idx = len(runner._triggers())
    now = time.time()
    runner._interaction_started_at = now - 61
    runner._last_activity = runner._play_cursor = now - 4
    return advanced


@in_a_loop
async def test_the_closing_line_survives_a_probe_that_kept_room_noise(monkeypatch):
    runner, session, page = runner_for("S1A")
    played = []

    async def play(pcm):
        played.append(pcm)
    page.send_bytes = play
    advanced = _past_the_timebox(runner)
    # gemini-3.5-transcribe's answer to a buffer nobody spoke in: null,
    # which the adapter writes as "[no speech]".
    hearing = Hearing(completed(None), blocked=True)
    async with bridge(monkeypatch, [hearing]) as (rt, sock, tts, _):
        async with pump(runner, rt):
            # The room since their last line: quiet, with 200 ms over the
            # voiced bar (the session's own buffer_voiced_ms).
            await send_ms(rt, QUIET, 1000)
            await send_ms(rt, LOUD, 200)
            await send_ms(rt, QUIET, 1000)
            assert await runner._proactive_handoff() is True
            assert runner._handoff_briefed and runner._handoff_probed
            (kept,) = session.store.of("probe_buffer_kept")
            assert kept["buffer_voiced_ms"] == 200
            assert not rt._commit_tags[-1]["probe"], "committed as their turn"
            await asyncio.wait_for(hearing.started.wait(), 2)
            await until(lambda: rt.responding)
            hearing.ready.set()
            await until(lambda: session.store.of("user_turn_suppressed"))
            (gone,) = session.store.of("user_turn_suppressed")
            assert gone["reason"] == "no_speech" and gone["text"] == "[no speech]"
            await until(lambda: session.store.of("reply_to_suppressed_turn")
                        or session.store.of("suppressed_turn_reply_cancelled"))
            # The line the watchdog asked for is still coming.
            assert not session.store.of("suppressed_turn_reply_cancelled")
            assert not any(f["type"] == "response.cancel" for f in sock.sent)
            (event,) = session.store.of("reply_to_suppressed_turn")
            assert event["kept"] == "handoff" and event["reason"] == "no_speech"
            assert not sock._reply.done()
            # It is spoken, and the turn that speaks it moves the encounter on.
            tts.audio()
            tts.finish()
            await until(lambda: session.store.of("interaction_timeboxed"))
            assert played, "the participant heard it"
            assert advanced == [0]
            (line,) = session.store.of("assistant_turn")
            assert line["agent_id"] == "riley" and not line["interrupted"]
            assert not session.store.of("user_turn"), "nobody said anything"


@in_a_loop
async def test_a_closing_line_nobody_asked_for_yet_is_still_withdrawn(monkeypatch):
    """Briefed at the end of a turn, not yet asked for by the watchdog: a
    noise the page committed as a turn is answered by nobody, as before, and
    the watchdog asks once the participant has been quiet HANDOFF_IDLE_S."""
    runner, session, _ = runner_for("S1A")
    _past_the_timebox(runner)
    session.append_user("I'll handle it myself first.")
    hearing = Hearing(completed(None), blocked=True)
    async with bridge(monkeypatch, [hearing]) as (rt, sock, _tts, _):
        async with pump(runner, rt):
            await runner._brief_handoff(61.0)
            assert runner._handoff_briefed and not runner._handoff_probed
            await send_ms(rt, LOUD, 800)
            await rt.commit_turn()
            await asyncio.wait_for(hearing.started.wait(), 2)
            await until(lambda: rt.responding)
            hearing.ready.set()
            await until(lambda: session.store.of("suppressed_turn_reply_cancelled"))
            assert any(f["type"] == "response.cancel" for f in sock.sent)
            assert not session.store.of("reply_to_suppressed_turn")
            # Still to be asked for: the note is pending and the probe unspent.
            assert (runner._pending_direction or {}).get("source") == "handoff"
            assert not runner._handoff_probed
