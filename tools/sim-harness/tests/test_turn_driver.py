"""The turn-level driver: send one line, wait for the character to finish, send
the next, then end the encounter with advance_interaction (not by closing the
socket). Frame names are the ones tools/sim/driver.py reads: session,
assistant_started, assistant_text_final, assistant_done, assistant_interrupted,
floor_held, encounter_complete, error, user_transcript; binary frames are
agent audio. Time is virtual, so these run instantly."""
import asyncio
import json

import pytest

from harness import turn_driver as TD

CHUNK = 3200


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def now(self):
        return self.t

    async def sleep(self, dt):
        self.t += dt
        await asyncio.sleep(0)

    async def until(self, t):
        while self.t < t:
            await asyncio.sleep(0)


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, data):
        self.sent.append(data)

    def json_sent(self):
        return [json.loads(x) for x in self.sent if isinstance(x, str)]

    def audio_sent(self):
        return [x for x in self.sent if isinstance(x, (bytes, bytearray))]


def make(**kw):
    clock, ws = FakeClock(), FakeWS()
    s = TD.TurnSession(ws, clock=clock, **kw)
    return s, ws, clock


def reply_script(s, clock, start, *, text="I have already called twice.", audio_s=2.0, turn=1,
                 agent="Teresa", done_after=1.0):
    """The server's side of one reply, at virtual time `start` + clock.t0."""
    t0 = clock.t
    async def run():
        await clock.until(t0 + start)
        s.handle_frame(json.dumps({"type": "assistant_started", "turn": turn, "agent_name": agent}))
        s.handle_frame(b"\x00" * int(audio_s * 32000))
        s.handle_frame(json.dumps({"type": "assistant_text_final", "text": text, "agent_id": "teresa"}))
        await clock.until(t0 + start + done_after)
        s.handle_frame(json.dumps({"type": "assistant_done", "turn": turn}))
    return asyncio.ensure_future(run())


def test_speak_sends_the_line_in_100ms_chunks_in_real_time():
    async def go():
        s, ws, clock = make()
        t0 = clock.t
        await s.speak(b"\x01\x02" * (CHUNK // 2) * 3)
        assert len(ws.audio_sent()) == 3 and all(len(c) == CHUNK for c in ws.audio_sent())
        assert abs((clock.t - t0) - 0.3) < 0.011
    asyncio.run(go())


def test_wait_reply_returns_the_text_after_the_audio_would_have_finished_playing():
    async def go():
        s, ws, clock = make()
        await s.speak(b"\x01\x02" * CHUNK)
        task = reply_script(s, clock, 0.5, audio_s=2.0)
        t_before = clock.t
        reply = await s.wait_reply(timeout=30)
        await task
        assert reply.text == "I have already called twice."
        assert reply.agent == "Teresa" and reply.turn == 1
        # started at +0.5 s with 2 s of audio, so the page would finish at about +2.5 s
        assert clock.t - t_before >= 2.5
        phases = [(m["phase"], m["turn"]) for m in ws.json_sent() if m.get("type") == "playback"]
        assert phases == [("start", 1), ("end", 1)]
    asyncio.run(go())


def test_two_texts_from_one_turn_of_the_call_are_both_kept():
    async def go():
        s, ws, clock = make()
        await s.speak(b"\x01\x02" * CHUNK)
        t0 = clock.t
        async def script():
            await clock.until(t0 + 0.3)
            s.handle_frame(json.dumps({"type": "assistant_started", "turn": 1, "agent_name": "Teresa"}))
            s.handle_frame(b"\x00" * 32000)
            s.handle_frame(json.dumps({"type": "assistant_text_final", "text": "First part.", "agent_id": "teresa"}))
            s.handle_frame(json.dumps({"type": "assistant_text_final", "text": "Second part.", "agent_id": "teresa"}))
            s.handle_frame(json.dumps({"type": "assistant_done", "turn": 1}))
        t = asyncio.ensure_future(script())
        reply = await s.wait_reply(timeout=30)
        await t
        assert reply.text == "First part. Second part."
    asyncio.run(go())


def test_no_reply_within_the_timeout_is_none_not_an_exception():
    async def go():
        s, ws, clock = make()
        await s.speak(b"\x01\x02" * CHUNK)
        assert await s.wait_reply(timeout=5) is None
        assert len(ws.audio_sent()) > 1, "silence keeps streaming while it waits"
    asyncio.run(go())


def test_an_interrupted_reply_still_ends_and_is_flagged():
    async def go():
        s, ws, clock = make()
        await s.speak(b"\x01\x02" * CHUNK)
        t0 = clock.t
        async def script():
            await clock.until(t0 + 0.3)
            s.handle_frame(json.dumps({"type": "assistant_started", "turn": 1, "agent_name": "Teresa"}))
            s.handle_frame(b"\x00" * 16000)
            s.handle_frame(json.dumps({"type": "assistant_text_final", "text": "Hold on", "agent_id": "teresa"}))
            await clock.until(t0 + 0.8)
            s.handle_frame(json.dumps({"type": "assistant_interrupted"}))
            s.handle_frame(json.dumps({"type": "assistant_done", "turn": 1}))
        t = asyncio.ensure_future(script())
        reply = await s.wait_reply(timeout=30)
        await t
        assert reply.interrupted is True and reply.text == "Hold on"
        ends = [m for m in ws.json_sent() if m.get("type") == "playback" and m["phase"] == "end"]
        assert ends and ends[0]["interrupted"] is True
    asyncio.run(go())


def test_error_frames_are_collected_not_raised():
    async def go():
        s, ws, clock = make()
        s.handle_frame(json.dumps({"type": "error", "message": "voice socket dropped"}))
        assert s.error_frames == ["voice socket dropped"]
    asyncio.run(go())


def test_the_learners_own_transcript_is_kept_for_comparison():
    s, ws, clock = make()
    s.handle_frame(json.dumps({"type": "user_transcript", "final": True, "text": "Hello there."}))
    s.handle_frame(json.dumps({"type": "user_transcript", "final": False, "text": "Hel"}))
    assert s.heard == ["Hello there."]


def test_end_sends_advance_interaction_and_returns_when_the_encounter_completes():
    async def go():
        s, ws, clock = make()
        t0 = clock.t
        async def script():
            await clock.until(t0 + 0.5)
            s.handle_frame(json.dumps({"type": "encounter_complete"}))
        t = asyncio.ensure_future(script())
        assert await s.end() is True
        await t
        assert {"type": "advance_interaction"} in ws.json_sent()
    asyncio.run(go())


def test_end_waits_out_a_floor_hold_and_asks_again():
    async def go():
        s, ws, clock = make()
        t0 = clock.t
        async def script():
            await clock.until(t0 + 0.2)
            s.handle_frame(json.dumps({"type": "floor_held", "reason": "move_on", "seconds_left": 20}))
            await clock.until(t0 + 22)
            s.handle_frame(json.dumps({"type": "encounter_complete"}))
        t = asyncio.ensure_future(script())
        assert await s.end() is True
        await t
        asks = [m for m in ws.json_sent() if m.get("type") == "advance_interaction"]
        assert len(asks) == 2 and clock.t - t0 >= 21
    asyncio.run(go())


def test_end_gives_up_after_max_tries_and_says_so():
    async def go():
        s, ws, clock = make()
        assert await s.end(max_tries=2, answer_wait=3) is False
        asks = [m for m in ws.json_sent() if m.get("type") == "advance_interaction"]
        assert len(asks) == 2
    asyncio.run(go())


class FakeSource:
    def __init__(self, lines):
        self.lines = list(lines)
        self.history_seen = []

    async def next_line(self, history, turn):
        self.history_seen.append(list(history))
        return self.lines.pop(0) if self.lines else TD.END


def synth(text):
    return b"\x01\x02" * CHUNK


async def fake_server(s, clock, delay=0.4):
    """The server's side of a whole call: answer every spoken line after `delay`."""
    answered = 0
    while True:
        await asyncio.sleep(0)
        if s.speech_count > answered:
            answered += 1
            t, n = clock.t, answered

            async def one(n=n, t=t):
                await clock.until(t + delay)
                s.handle_frame(json.dumps({"type": "assistant_started", "turn": n, "agent_name": "Teresa"}))
                s.handle_frame(b"\x00" * 32000)
                s.handle_frame(json.dumps({"type": "assistant_text_final", "text": f"reply {n}",
                                           "agent_id": "teresa"}))
                s.handle_frame(json.dumps({"type": "assistant_done", "turn": n}))
            asyncio.ensure_future(one())
        if any(m.get("type") == "advance_interaction" for m in s._ws.json_sent()):
            s.handle_frame(json.dumps({"type": "encounter_complete"}))
            return


def test_the_conversation_stops_at_max_turns_then_ends_the_encounter():
    async def go():
        s, ws, clock = make()
        source = FakeSource(["one", "two", "three", "four", "five"])
        srv = asyncio.ensure_future(fake_server(s, clock))
        result = await TD.run_conversation(s, source, synth, max_turns=3, pauses=[0, 0, 0])
        srv.cancel()
        assert result.ended_by == "max_turns" and len(result.turns) == 3
        assert [t["learner"] for t in result.turns] == ["one", "two", "three"]
        assert [t["reply"] for t in result.turns] == ["reply 1", "reply 2", "reply 3"]
        assert any(m.get("type") == "advance_interaction" for m in ws.json_sent())
    asyncio.run(go())


def test_the_persona_can_end_the_call_early_with_end():
    async def go():
        s, ws, clock = make()
        source = FakeSource(["one", "two"])           # then END
        srv = asyncio.ensure_future(fake_server(s, clock))
        result = await TD.run_conversation(s, source, synth, max_turns=10, pauses=[0] * 10)
        srv.cancel()
        assert result.ended_by == "persona" and len(result.turns) == 2
    asyncio.run(go())


def test_two_turns_with_no_reply_stop_the_call_instead_of_looping():
    async def go():
        s, ws, clock = make(reply_timeout=3)
        source = FakeSource(["one", "two", "three", "four"])
        result = await TD.run_conversation(s, source, synth, max_turns=10, pauses=[0] * 10)
        assert result.ended_by == "no_reply" and len(result.turns) == 2
        assert all(t["reply"] is None for t in result.turns)
    asyncio.run(go())


def test_the_history_the_persona_sees_has_the_characters_replies():
    async def go():
        s, ws, clock = make()
        source = FakeSource(["one", "two"])
        srv = asyncio.ensure_future(fake_server(s, clock))
        await TD.run_conversation(s, source, synth, max_turns=5, pauses=[0] * 5)
        srv.cancel()
        assert source.history_seen[0] == []
        assert source.history_seen[1] == [{"speaker": "learner", "text": "one"},
                                          {"speaker": "character", "text": "reply 1"}]
    asyncio.run(go())


def test_the_conversation_stops_starting_turns_once_the_wall_clock_cap_is_reached():
    async def go():
        s, ws, clock = make()
        source = FakeSource(["one", "two", "three", "four", "five", "six"])
        srv = asyncio.ensure_future(fake_server(s, clock))
        # each turn takes about 3 s of virtual time (speak 0.3 s + reply 0.4 s + 1.5 s settle + pause)
        result = await TD.run_conversation(s, source, synth, max_turns=10, pauses=[1.0] * 10, max_wall_s=7)
        srv.cancel()
        assert result.ended_by == "max_wall" and 1 <= len(result.turns) < 6
        assert any(m.get("type") == "advance_interaction" for m in ws.json_sent())
    asyncio.run(go())


def test_without_a_wall_cap_the_conversation_is_limited_by_turns_only():
    async def go():
        s, ws, clock = make()
        source = FakeSource(["one", "two"])
        srv = asyncio.ensure_future(fake_server(s, clock))
        result = await TD.run_conversation(s, source, synth, max_turns=10, pauses=[0] * 10)
        srv.cancel()
        assert result.ended_by == "persona"
    asyncio.run(go())
