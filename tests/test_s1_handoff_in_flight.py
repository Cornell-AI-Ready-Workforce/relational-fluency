"""Pipeline 2026-11-28a: the S1 hand-off's closing line is actually said, and
the next character does not arrive late.

S1A sim, 2026-11-28 (s_1795890618_59f050). The participant spoke again while
turn 3's steering review ran; that review's _maybe_advance briefed the closing
line at 70.9 s with the reply to their new line already asked for (69.9 s).
That reply took the note at its end, so the closing line was recorded as said
and Riley was replaced by Sam with no goodbye (the judge's "hand-off not made"
in 5 of 15 S1A reports). The switch then waited on the next steering review
and came 6.7 s after Riley's last line ended, 0.7 s into the participant's next
sentence.
"""
import asyncio
import time

from test_final_runner_voice import on_model, GPT  # noqa: F401  (fixture)
from test_record_accuracy import in_a_loop, one_to_one, pcm
from test_s1_timebox import _events, _timeboxed


def test_a_reply_already_in_flight_does_not_take_the_closing_note(on_model, monkeypatch):
    on_model(GPT)

    async def go():
        runner, advanced = _timeboxed(monkeypatch)
        # The participant spoke during the last turn's review: the reply to
        # that line is on its way when the review's _maybe_advance runs.
        runner.rt.responding = True
        await runner._maybe_advance()
        assert runner._handoff_briefed and not advanced
        # That reply ends. It was asked for without the note: not its turn.
        assert runner._take_direction() is None
        (kept,) = _events(runner, "handoff_note_kept")
        assert kept["reason"] == "reply_in_flight_when_briefed"
        runner.rt.responding = False
        await runner._maybe_advance()
        assert not advanced                       # the goodbye is still owed
        assert runner._pending_direction["source"] == "handoff"
        # The reply asked for under the note takes it, and the encounter moves on.
        assert runner._take_direction()["source"] == "handoff"
        await runner._maybe_advance()
        assert advanced == [0]
    asyncio.run(go())


def test_a_note_briefed_with_nothing_in_flight_is_taken_as_before(on_model, monkeypatch):
    on_model(GPT)

    async def go():
        runner, advanced = _timeboxed(monkeypatch)
        await runner._maybe_advance()
        assert runner._handoff_briefed
        assert runner._take_direction()["source"] == "handoff"
        assert not _events(runner, "handoff_note_kept")
        await runner._maybe_advance()
        assert advanced == [0]
    asyncio.run(go())


def _stub_turn_end(runner):
    calls = []

    async def steer():
        calls.append("steer")

    async def advance():
        calls.append(("advance", round(time.time(), 2)))
    runner._steer, runner._maybe_advance = steer, advance
    return calls


@in_a_loop
async def test_the_closing_line_moves_on_when_it_has_played_without_a_review(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    runner._play_cursor = time.time() + 0.4       # the goodbye is still playing
    started = time.time()
    await runner._finalize_turn(runner.agent_id, runner.agent, rt,
                                ["I have to get back. Sam is by the elevators."],
                                {"source": "handoff", "agent_id": runner.agent_id},
                                audio_bytes=pcm(1.0))
    assert [c if isinstance(c, str) else c[0] for c in calls] == ["advance"]
    assert time.time() - started >= 0.35


@in_a_loop
async def test_any_other_turn_is_still_reviewed_first(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    runner._play_cursor = time.time() + 5.0
    started = time.time()
    await runner._finalize_turn(runner.agent_id, runner.agent, rt,
                                ["He had your pivot tables up on the screen."],
                                None, audio_bytes=pcm(1.0))
    assert [c if isinstance(c, str) else c[0] for c in calls] == ["steer", "advance"]
    assert time.time() - started < 2.0


@in_a_loop
async def test_a_closing_line_the_participant_cut_is_reviewed_as_before(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    await runner._finalize_turn(runner.agent_id, runner.agent, rt,
                                ["I have to get"],
                                {"source": "handoff", "agent_id": runner.agent_id},
                                interrupted=True, audio_bytes=pcm(0.5))
    assert [c if isinstance(c, str) else c[0] for c in calls] == ["steer", "advance"]


@in_a_loop
async def test_the_wait_ends_when_the_participant_cuts_the_line(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    runner._play_cursor = time.time() + 5.0
    started = time.time()
    wait = asyncio.ensure_future(runner._until_line_played())
    await asyncio.sleep(0.2)
    runner._play_cursor = time.time()             # a barge-in pulls it back
    await asyncio.wait_for(wait, 1.0)
    assert time.time() - started < 1.0
