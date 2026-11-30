"""Pipeline 2026-11-28a: a room member whose own last line was cut off is told
so when it is next given the floor.

S3A sim, 2026-11-28 (s_1795890621_b5dc19), and the earlier 20a9ab3 run: the
cut line is kept in the member's history as the words that were heard, so it
ends mid-sentence, and the member finished it. Casey, cut at "...Because it all
goes out under", answered "What do you need from me this week?" with "my name,
I am worried I will be blamed the first time one is wrong."
Real room, runner and cascade; only HTTP and ElevenLabs are fake.
"""
import asyncio
import time

import pytest

from server import group_room as gr
from server.voice import realtime as R
from cascade_room_harness import (CASCADE, CASCADE_ROOM_GRANT_NUDGE, Transcript,
                                  WORDS2, wire, speak, finished, user_lines)
from test_room_member_reconnect import Room, in_a_loop, until  # noqa: F401
from test_room_routing_keep import ASKED, _room


@in_a_loop
async def test_a_member_whose_last_line_was_cut_is_told_not_to_finish_it(monkeypatch):
    again = "Priya, one more thing, when does the green heron schedule start"
    chats, _ = wire(monkeypatch, [Transcript(), Transcript(WORDS2), Transcript(again)])
    h = await Room(monkeypatch, model=CASCADE).open()
    try:
        await speak(h)
        await until(lambda: len(chats) == 1)
        await finished(h)
        assert user_lines(chats[0])[-1] == CASCADE_ROOM_GRANT_NUDGE
        # Priya's last line was cut off; the next line is said to her.
        h.runner._cut_members.add("priya")
        await speak(h)
        await until(lambda: len(chats) == 2)
        await finished(h)
        assert user_lines(chats[1])[-1] == gr._CUT_GRANT_NUDGE
        assert h.room.last_grant == {"agent_id": "priya", "via": "text_prompt",
                                     "after_cut": True}
        # She said a whole line since, so the next grant is the plain one,
        # once that line has finished playing (spoken over, it is cut too).
        assert "priya" not in h.runner._cut_members
        left = h.runner._play_cursor - time.time()
        assert left < 5
        await asyncio.sleep(max(0.0, left) + 0.05)
        await speak(h)
        await until(lambda: len(chats) == 3)
        await finished(h)
        assert user_lines(chats[2])[-1] == CASCADE_ROOM_GRANT_NUDGE
        assert "after_cut" not in h.room.last_grant
    finally:
        await h.close()


def test_a_partly_heard_line_marks_its_speaker_and_a_whole_one_clears_it(monkeypatch):
    runner, session, room, grants = _room(monkeypatch, said="So that is that.")
    dan = next(a for a in runner._resolve_agents() if a.id == "dan")
    asyncio.run(runner._finalize_member(dan, ASKED, audio_bytes=96000))
    assert runner._cut_members == set()
    # Cut a third of the way through: his history ends mid-sentence.
    now = time.time()
    runner._last_played = {"agent_id": "dan", "start": now - 1.0,
                           "end": now + 2.0, "text": ASKED}
    runner._cut_last_played(now=now)
    assert runner._cut_members == {"dan"}
    # The next line he says to its end clears it.
    asyncio.run(runner._finalize_member(dan, ASKED, audio_bytes=96000))
    assert runner._cut_members == set()


def test_a_line_nobody_heard_any_of_leaves_no_sentence_to_finish(monkeypatch):
    runner, session, room, grants = _room(monkeypatch, said="So that is that.")
    dan = next(a for a in runner._resolve_agents() if a.id == "dan")
    asyncio.run(runner._finalize_member(dan, ASKED, audio_bytes=96000))
    now = time.time()
    runner._last_played = {"agent_id": "dan", "start": now,
                           "end": now + 3.0, "text": ASKED}
    runner._cut_last_played(now=now)
    assert runner._cut_members == set()


def test_the_cue_says_what_to_do_and_is_never_spoken():
    cue = gr._CUT_GRANT_NUDGE
    assert cue.startswith("(For you alone, never say this out loud:")
    assert "Do not finish" in cue and "new sentence" in cue
    assert cue != CASCADE_ROOM_GRANT_NUDGE


@pytest.mark.parametrize("heard,kept", [
    # The sentences heard whole stay; the unfinished one after them goes.
    ("Most of Nadia's queue landed on me, and there is more of it than I can carry. "
     "Because it all goes out under",
     "Most of Nadia's queue landed on me, and there is more of it than I can carry."),
    # No whole sentence: back to the last clause, closed.
    ("I'm sorry for asking, but eighteen of Nadia's reviews landed on me, "
     "and there is more of it than",
     "I'm sorry for asking, but eighteen of Nadia's reviews landed on me."),
    # Nothing to end on: every heard word, closed, never left open.
    ("Forty open reviews sit on three", "Forty open reviews sit on three."),
    ("Priya, I know what happened last", "Priya, I know what happened last."),
    ("Is that it?", "Is that it?"),
    ("", ""),
])
def test_a_cut_line_is_kept_to_its_last_clause(heard, kept):
    assert R.close_cut_line(heard) == kept


def test_only_a_cut_line_is_closed_and_only_on_the_cascade():
    rt = R.RealtimeVoiceSession.__new__(R.RealtimeVoiceSession)
    rt.model = CASCADE
    assert rt._kept_words("We go live on the ninth, and Support") == \
        "We go live on the ninth, and Support"          # a whole line: untouched
    assert rt._kept_words("We go live on the ninth, and Support…") == \
        "We go live on the ninth."
    rt.model = "gpt-realtime-2.1"
    assert rt._kept_words("We go live on the ninth, and Support…") == \
        "We go live on the ninth, and Support…"
