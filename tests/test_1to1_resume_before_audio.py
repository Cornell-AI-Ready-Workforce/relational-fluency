"""#322, one-to-one: a participant who pauses mid-sentence and carries on
before the reply has started playing is not talked over.

#366 fixed this for rooms, where the floor holder is cut by the ordinary
barge-in. A 1:1 turn opens only on the reply's first text, so until then the
barge-in did nothing and the whole reply played over the participant; between
the first text and the first audio the unheard line was written as a turn.
"""
import asyncio

import pytest

from cascade_room_harness import (CASCADE, QUIET, WORDS, Transcript, wire,
                                  speak, assert_heard)
from test_bridge_correctness import LOUD, FakeSession, PageWS, settle
from test_room_member_reconnect import in_a_loop, until
from test_room_resume_before_audio import SECOND, gated_voice, feed
from server import realtime_voice_session as rvs
from server.voice import realtime as R

SCENARIOS = ["S1A", "S1B", "S2A", "S2B"]
EARLIER = "can you say more about what happened in that meeting"


class OneToOne:
    """The real runner, bridge and cascade on a 1:1 scenario."""

    def __init__(self, scenario):
        self.session = FakeSession(scenario)
        self.page = PageWS()
        self.runner = rvs.RealtimeVoiceSessionRunner(self.session, self.page)

    async def open(self):
        rt = R.RealtimeVoiceSession(instructions="You are a colleague.",
                                    model=CASCADE, api_key="k")
        await rt.connect()
        self.runner.rt = rt
        self.pump = asyncio.create_task(self.runner._model_to_client())
        return self

    def of(self, type_):
        return self.session.store.of(type_)

    async def finished(self, turns):
        await until(lambda: len(self.of("assistant_turn")) >= turns, 10)
        await settle(self.runner)
        await asyncio.sleep(0.3)

    async def close(self):
        await settle(self.runner)
        self.runner._closed = True
        self.pump.cancel()
        await asyncio.gather(self.pump, return_exceptions=True)
        await self.runner.rt.close()


def gates(monkeypatch, at, transcripts):
    """(chats, shut, release): the reply is held before its first text
    (`model`) or between its text and its first audio (`voice`)."""
    if at == "model":
        model = asyncio.Event()
        model.set()
        chats, _ = wire(monkeypatch, transcripts, chat_gate=model)
        return chats, model.clear, model.set
    chats, _ = wire(monkeypatch, transcripts)
    held = []

    def shut():
        held.append(gated_voice(monkeypatch))

    return chats, shut, lambda: held and held[-1].set()


@pytest.mark.parametrize("earlier_reply", [False, True])
@pytest.mark.parametrize("at", ["model", "voice"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_short_pause_and_carrying_on(monkeypatch, scenario, at, earlier_reply):
    """`earlier_reply`: the character has already played a full reply, so
    nothing counted for that one may pass for this one playing."""
    @in_a_loop
    async def run():
        lines = ([EARLIER] if earlier_reply else []) + [WORDS, SECOND]
        chats, shut, release = gates(monkeypatch, at,
                                     [Transcript(t) for t in lines])
        h = await OneToOne(scenario).open()
        try:
            if earlier_reply:
                await speak(h)
                await h.finished(1)
                assert h.page.binary
                await asyncio.sleep(0.4)            # and finishes playing
            turns, sent = len(h.of("assistant_turn")), len(h.page.binary)
            fired = len(h.of("trigger_fired"))
            shut()

            await speak(h)                          # the first part, committed
            await until(lambda: len(chats) == turns + 1)
            await asyncio.sleep(0.3)
            await feed(h, [LOUD] * 60)              # carrying on
            release()
            await asyncio.sleep(0.4)
            assert len(h.page.binary) == sent, (
                "the character spoke while the participant was speaking")
            assert len(h.of("assistant_turn")) == turns, "an unheard line written"
            (drop,) = h.of("split_turn_dropped_unheard")
            assert drop["since_commit_s"] >= 0

            # A beat briefed for the dropped reply goes back to be fired again.
            briefed = h.of("trigger_fired")[fired:]
            back = h.of("trigger_undelivered")
            assert [b["index"] for b in back] == [b["index"] for b in briefed]
            assert all(b["reason"] == "reply_unheard_on_resume" for b in back)

            await feed(h, [QUIET] * 120)            # they finish
            await h.finished(turns + 1)
            assert len(chats) == turns + 2
            assert len(h.of("assistant_turn")) == turns + 1, "answered once"
            assert not h.of("assistant_turn")[-1]["interrupted"]
            assert len(h.page.binary) > sent
            assert_heard(chats[-1], lines)
            again = h.of("trigger_fired")[fired + len(briefed):]
            assert ([b["trigger_id"] for b in again]
                    == [b["trigger_id"] for b in briefed])
        finally:
            release()
            await h.close()
    run()


@in_a_loop
async def test_a_reply_already_playing_is_cut_as_before(monkeypatch):
    """The control: part of the reply was heard, so it is an ordinary
    interruption, written as a turn cut off."""
    chats, _ = wire(monkeypatch, [Transcript(WORDS), Transcript(SECOND)])
    release = gated_voice(monkeypatch, let_through=1)
    h = await OneToOne("S1A").open()
    try:
        await speak(h)
        await until(lambda: h.page.binary)
        await feed(h, [LOUD] * 60)
        await h.finished(1)
        assert h.of("assistant_turn")[0]["interrupted"]
        assert not h.of("split_turn_dropped_unheard")
        assert not h.of("trigger_undelivered")
    finally:
        release.set()
        await h.close()


@pytest.mark.parametrize("heard", ["", "(coughs)"])
def test_a_noise_that_drops_the_reply_still_gets_it_answered(monkeypatch, heard):
    """The barge-in bar is loudness and duration, so a cough can clear it. Its
    commit's reply is then the only answer the first line will get, and is not
    withdrawn with the no-speech transcript."""
    @in_a_loop
    async def run():
        chats, shut, release = gates(monkeypatch, "model",
                                     [Transcript(WORDS), Transcript(heard)])
        h = await OneToOne("S1A").open()
        try:
            shut()
            await speak(h)
            await until(lambda: len(chats) == 1)
            await feed(h, [LOUD] * 25 + [QUIET] * 120)
            await until(lambda: h.of("reply_to_suppressed_turn"))
            release()
            await h.finished(1)
            (kept,) = h.of("reply_to_suppressed_turn")
            assert kept["kept"] == "dropped_line"
            assert len(h.of("assistant_turn")) == 1 and h.page.binary
        finally:
            release()
            await h.close()
    run()


# Words over the 560 ms the noise holds: the rate gate takes them as invented.
INVENTED = " ".join(["thank you so much for watching this video"] * 3)


@pytest.mark.parametrize("heard", ["", "(coughs)", INVENTED])
def test_a_noise_transcribed_before_the_commit_returns(monkeypatch, heard):
    """The commit also asks for the reply, and that can outlast the noise's
    transcript (CI, Python 3.11). The reply is still the one owed to the first
    line, and is not withdrawn."""
    @in_a_loop
    async def run():
        chats, shut, release = gates(monkeypatch, "model",
                                     [Transcript(WORDS), Transcript(heard)])
        real = R.RealtimeVoiceSession.commit_turn
        h = await OneToOne("S1A").open()

        async def slow(rt, **kw):
            sent = await real(rt, **kw)
            await until(lambda: h.of("user_turn_suppressed"))
            await asyncio.sleep(0.1)
            return sent

        try:
            shut()
            await speak(h)
            await until(lambda: len(chats) == 1)
            monkeypatch.setattr(R.RealtimeVoiceSession, "commit_turn", slow)
            await feed(h, [LOUD] * 25 + [QUIET] * 120)
            release()
            await h.finished(1)
            assert not h.of("suppressed_turn_reply_cancelled")
            assert len(h.of("assistant_turn")) == 1 and h.page.binary
        finally:
            release()
            await h.close()
    run()


@in_a_loop
async def test_a_noise_too_short_to_commit_still_gets_it_answered(monkeypatch):
    chats, shut, release = gates(monkeypatch, "model", [Transcript(WORDS)])
    h = await OneToOne("S1A").open()
    try:
        shut()
        await speak(h)
        await until(lambda: len(chats) == 1)
        monkeypatch.setenv("PARTICIPANT_COMMIT_MIN_VOICED_MS", "2000")
        await feed(h, [LOUD] * 25 + [QUIET] * 120)
        assert h.of("split_turn_dropped_unheard")
        assert h.of("participant_turn_discarded")
        release()
        await h.finished(1)
        assert len(h.of("assistant_turn")) == 1 and h.page.binary
    finally:
        release()
        await h.close()
