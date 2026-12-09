"""#322: a participant who resumes before the reply has started playing is
spoken over.

The timing replayed is S3A s_1795923209_bc7399 (build 63d5d9b), session clock:

  67.96  the 900 ms end of turn closes the first part
  68.65  its transcript arrives, nothing is pending, Alex is granted
  68.76  the participant is speaking again, 0.8 s after the commit
  68.96  split_turn_extended: inside ROOM_SPLIT_TURN_S, so the reply is kept
  69.91  Alex's audio starts, over the participant
  ~72.2  the participant stops

The resume hold (#299, #333) looks only before the grant, and the split-turn
rule (#24) keeps a granted reply whether or not any of it has been heard. A
reply nobody has heard a sample of should be dropped, and the whole turn
answered once. A reply already playing is left alone, as before.
"""
import asyncio

from cascade_room_harness import (CASCADE, QUIET, WORDS, Transcript, wire,
                                  speak, finished, assert_heard, user_lines)
from test_bridge_correctness import LOUD
from test_cascade_voice import FakeTTS
from test_room_member_reconnect import Room, in_a_loop, until
from server import group_room as gr
from server.voice import cascade

SECOND = "and the second part of that same thought about the rota"


def gated_voice(monkeypatch, *, let_through=0):
    """A reply's audio stops after `let_through` messages from ElevenLabs
    until `release` is set. With 0 this is the gap between the grant and the
    first audio (1.2 s in the session)."""
    release = asyncio.Event()

    class Gated(FakeTTS):
        passed = 0

        async def __anext__(self):
            message = await super().__anext__()
            if self.passed >= let_through:
                await release.wait()
            self.passed += 1
            return message

    async def opener():
        return Gated({})
    monkeypatch.setattr(cascade, "open_tts", opener)
    return release


async def feed(h, frames):
    h.page._frames = frames
    await h.runner._client_to_model()


def heard_replies(h):
    return [t for t in h.of("assistant_turn") if t.get("audio_ms")]


@in_a_loop
async def test_a_reply_not_yet_playing_is_dropped_and_the_turn_answered_once(monkeypatch):
    chats, _ = wire(monkeypatch, [Transcript(WORDS), Transcript(SECOND)])
    release = gated_voice(monkeypatch)
    h = await Room(monkeypatch, model=CASCADE, scenario="S3A").open()
    try:
        await speak(h)                              # first part, committed
        await until(lambda: len(chats) == 1)        # granted, no audio yet
        assert h.page.binary == []
        await asyncio.sleep(0.8)                    # 67.96 -> 68.76
        await feed(h, [LOUD] * 60)                  # speaking again
        assert h.runner.vad.speaking and h.runner.vad.barge_in
        assert not h.of("participant_resume_held")  # no hold, as in the session

        release.set()                               # the voice is now ready
        await asyncio.sleep(0.4)
        assert h.page.binary == [], (
            "a character's audio reached the page while the participant "
            "was still speaking")

        await feed(h, [QUIET] * 120)                # they finish
        await until(lambda: len(chats) == 2, 10)
        await finished(h)
        assert len(chats) == 2, "the whole turn is answered once, not twice"
        assert_heard(chats[-1], [WORDS, SECOND])
        assert len(heard_replies(h)) == 1, heard_replies(h)
        # The beat briefed for the dropped reply was never performed.
        (back,) = h.of("trigger_undelivered")
        assert back["reason"] == "reply_unheard_on_resume", back
        assert back["index"] == h.of("trigger_fired")[0]["index"]
        assert len(h.of("split_turn_dropped_unheard")) == 1
        assert not h.of("split_turn_extended")
        # #349: nothing of the dropped reply was heard, so it was not cut off
        # mid-line, and the next grant is not asked under the cut cue.
        assert not h.of("grant_after_cut")
        assert user_lines(chats[-1])[-1] != gr._CUT_GRANT_NUDGE
    finally:
        release.set()
        await h.close()


@in_a_loop
async def test_a_reply_already_playing_is_left_alone(monkeypatch):
    """The control, and #24 unchanged: some of the reply has reached the page,
    and it still holds the floor, when the participant resumes inside the
    window. It is not cancelled."""
    chats, _ = wire(monkeypatch, [Transcript(WORDS), Transcript(SECOND)])
    release = gated_voice(monkeypatch, let_through=1)
    h = await Room(monkeypatch, model=CASCADE, scenario="S3A").open()
    try:
        await speak(h)
        await until(lambda: h.page.binary)
        assert h.room.speaking
        await feed(h, [LOUD] * 60)
        (ev,) = h.of("split_turn_extended")
        assert not h.page.frames("assistant_interrupted")
        release.set()
        await feed(h, [QUIET] * 120)
        await until(lambda: len(chats) == 2, 10)
        await finished(h)
        assert not heard_replies(h)[0].get("interrupted")
    finally:
        release.set()
        await h.close()


@in_a_loop
async def test_an_earlier_reply_does_not_count_as_this_one_playing(monkeypatch):
    """The same, a turn later: the character granted the floor has already
    played a full reply. Nothing of the NEW reply has reached the page, so it
    is dropped too."""
    again = "Alex, can you say more about the handover"
    model = asyncio.Event()
    model.set()                                     # the first reply plays
    chats, _ = wire(monkeypatch, [Transcript(WORDS), Transcript(again),
                                  Transcript(SECOND)], chat_gate=model)
    h = await Room(monkeypatch, model=CASCADE, scenario="S3A").open()
    try:
        await speak(h)
        await until(lambda: h.page.binary)
        await finished(h)
        await until(lambda: not h.room.speaking)
        await asyncio.sleep(0.5)                    # and finishes playing
        (first,) = heard_replies(h)
        model.clear()
        sent = len(h.page.binary)

        await speak(h)                              # the same character again
        await until(lambda: len(chats) == 2)
        assert h.room.speaking == first["agent_id"]
        await asyncio.sleep(0.8)
        await feed(h, [LOUD] * 60)
        assert len(h.of("split_turn_dropped_unheard")) == 1
        assert not h.of("split_turn_extended")
        model.set()
        await asyncio.sleep(0.4)
        assert len(h.page.binary) == sent, (
            "a character's audio reached the page while the participant "
            "was still speaking")

        await feed(h, [QUIET] * 120)
        await until(lambda: len(chats) == 3, 10)
        await finished(h)
        assert_heard(chats[-1], [WORDS, again, SECOND])
        assert len(heard_replies(h)) == 2, heard_replies(h)
    finally:
        model.set()
        await h.close()
