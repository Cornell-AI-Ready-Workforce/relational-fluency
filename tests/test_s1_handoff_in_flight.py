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

import pytest

from test_final_runner_voice import make_runner, on_model, GPT  # noqa: F401  (fixture)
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


# --------------------------------------------------------------------------
# A reply under the closing-line note that does not hand over is not the
# closing line (S1A sim 2026-11-28, s_1795908287_1260bb: the note was in
# Riley's brief 1.3 s before the reply was asked for; she answered "could you
# explain the situation a bit more in detail?" and stopped, the reply counted
# as the closing line, and Sam arrived with no goodbye).
# --------------------------------------------------------------------------

CLOSING = ("I have to get back to my desk, but just so you know, Sam's standing "
           "right out by the elevators right now.")
NOT_CLOSING = ("He pulled up your slides from the shared drive and just went right "
               "through them point by point, acting like he built the whole model himself.")


@pytest.mark.parametrize("line,hands_over", [
    (CLOSING, True),
    ("I've got to get back before the stand-up. Oh, and Sam is out by the elevators.", True),
    ("Sam is by the elevator.", True),                       # singular
    (NOT_CLOSING, False),
    # Names him, as Riley does all along, but does not say where he is.
    ("This morning I watched Sam present your analysis to leadership.", False),
    ("", False),
])
def test_a_closing_line_names_who_is_next_and_where(on_model, monkeypatch, line, hands_over):
    on_model(GPT)
    runner, _ = _timeboxed(monkeypatch)
    assert runner._handoff_words() == ([["sam"]], {"elevators"})
    assert runner._hands_over(line) is hands_over


def test_the_words_come_from_the_scenarios_own_hand_off(on_model):
    on_model(GPT)
    runner, _ = make_runner("S1B")
    assert runner._handoff_words() == ([["drew"]], {"coffee", "machine"})
    assert runner._hands_over("I have to jump on a call. Drew's over at the coffee machine.")
    assert not runner._hands_over("Drew copied Priya and Tom on it, and that is not okay.")


def _kinds(calls):
    return [c if isinstance(c, str) else c[0] for c in calls]


@in_a_loop
async def test_a_reply_under_the_note_that_does_not_hand_over_leaves_the_line_owed(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    note = {"source": "handoff", "agent_id": runner.agent_id,
            "interaction": runner._interaction_id(),
            "stage_direction": "This is your last turn in this conversation."}
    runner._handoff_briefed = True                    # briefed, not yet asked for
    await runner._finalize_turn(runner.agent_id, runner.agent, rt, [NOT_CLOSING],
                                dict(note), audio_bytes=pcm(1.0))
    # An ordinary turn: reviewed, and the note is back for the next reply.
    assert _kinds(calls) == ["steer", "advance"]
    assert runner._pending_direction["source"] == "handoff"
    assert runner._handoff_probed is False            # the watchdog may ask for it
    (ev,) = session.store.of("handoff_line_not_said")
    assert ev["agent_id"] == runner.agent_id
    # Once per hand-off: the next reply under the note counts whatever it says.
    calls.clear()
    await runner._finalize_turn(runner.agent_id, runner.agent, rt, [NOT_CLOSING],
                                runner._take_direction(), audio_bytes=pcm(1.0))
    assert _kinds(calls) == ["advance"]
    assert len(session.store.of("handoff_line_not_said")) == 1
    assert runner._pending_direction is None


@in_a_loop
async def test_a_reply_that_hands_over_is_the_closing_line(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    note = {"source": "handoff", "agent_id": runner.agent_id,
            "interaction": runner._interaction_id()}
    await runner._finalize_turn(runner.agent_id, runner.agent, rt, [CLOSING],
                                note, audio_bytes=pcm(1.0))
    assert _kinds(calls) == ["advance"]
    assert not session.store.of("handoff_line_not_said")
    assert runner._pending_direction is None


def test_the_watchdog_asks_again_for_a_closing_line_that_was_not_said(on_model, monkeypatch):
    on_model(GPT)

    async def go():
        runner, advanced = _timeboxed(monkeypatch)
        await runner._maybe_advance()                              # briefed
        note = runner._take_direction()                            # a reply takes the note
        assert runner._handoff_line_owed(note, NOT_CLOSING) is True
        await runner._maybe_advance()
        assert not advanced                                        # the goodbye is owed
        assert await runner._proactive_handoff() is True
        assert runner._handoff_probed                              # asked for, in the quiet
        note = runner._take_direction()
        assert runner._handoff_line_owed(note, CLOSING) is False
        await runner._maybe_advance()
        assert advanced == [0]
        assert len(_events(runner, "handoff_line_not_said")) == 1
    asyncio.run(go())


@in_a_loop
async def test_a_line_the_watchdog_asked_for_counts_as_it_is(monkeypatch):
    runner, session, ws, rt = one_to_one(monkeypatch)
    calls = _stub_turn_end(runner)
    note = {"source": "handoff", "agent_id": runner.agent_id,
            "interaction": runner._interaction_id()}
    runner._handoff_briefed = runner._handoff_probed = True
    await runner._finalize_turn(runner.agent_id, runner.agent, rt, [NOT_CLOSING],
                                note, audio_bytes=pcm(1.0))
    assert _kinds(calls) == ["advance"]
    assert not session.store.of("handoff_line_not_said")


# --------------------------------------------------------------------------
# Under the closing-line note the character calls end_conversation and says
# nothing (S1A sim 2026-11-28, s_1795910542_6c0026: Riley at 70.3 s, and Sam
# was there with no goodbye).
# --------------------------------------------------------------------------

def _held_calls(runner):
    held = []

    async def answer(rt, ev, **kw):
        held.append(kw)
    runner._answer_held_call = answer
    return held


def test_an_end_call_in_place_of_the_closing_line_is_held_once(on_model, monkeypatch):
    on_model(GPT)

    async def go():
        runner, advanced = _timeboxed(monkeypatch)
        held = _held_calls(runner)
        await runner._maybe_advance()                              # briefed
        call = {"name": "end_conversation", "call_id": "call_1"}
        assert await runner._on_tool_call(runner.rt, call) is False
        assert not advanced
        assert held == [{"agent_id": runner.agent_id, "ask_reply": True,
                         "reason": "closing_line_owed"}]
        assert len(_events(runner, "handoff_end_held")) == 1
        assert runner._pending_direction["source"] == "handoff"    # still owed
        # A second call is not held: the encounter moves on, as before.
        assert await runner._on_tool_call(runner.rt, call) is False
        assert advanced == [0] and len(held) == 1
    asyncio.run(go())


def test_an_end_call_after_the_line_or_before_the_brief_moves_on(on_model, monkeypatch):
    on_model(GPT)

    async def go():
        call = {"name": "end_conversation", "call_id": "call_1"}
        # Before the timebox: no closing line is owed yet.
        runner, advanced = _timeboxed(monkeypatch)
        held = _held_calls(runner)
        assert await runner._on_tool_call(runner.rt, call) is False
        assert advanced == [0] and not held
        # The goodbye, then the call, in one reply.
        runner, advanced = _timeboxed(monkeypatch)
        held = _held_calls(runner)
        await runner._maybe_advance()
        runner._speaking = True
        assert await runner._on_tool_call(runner.rt, call) is False
        assert advanced == [0] and not held
        assert not _events(runner, "handoff_end_held")
    asyncio.run(go())
