"""Voice encounters on Gemini Live (speech-to-speech).

Replaces the v1 cascade, Deepgram STT -> text model -> ElevenLabs TTS, with a
single realtime session against the Cornell LiteLLM gateway. The browser
protocol is unchanged, so static/v2.html and participant.html keep working:
PCM16 in over the WebSocket, PCM16 out as binary frames, JSON control events.

This is the "session broker" of the architecture: it relays audio both ways,
lets the director steer the actor between turns, and records audio, transcript,
and the steering log.

Turn-taking lives here because the gateway does not expose Gemini's native VAD
(see server/voice/realtime.py).
"""

from __future__ import annotations

import asyncio
import difflib
import inspect
import re
import hashlib
import json
import math
import os
import time
import types
from typing import TYPE_CHECKING, Dict, List, Optional

from .director import Director, DIRECTOR_MAX_SPEAKERS
# Per-turn latency stages and the page's playback acks (issue #25). Record only.
from .turn_timing import NullTimer, TurnTimer
from .reply_trace import bind as bind_reply_trace, context as trace_context, observe


#: A sentence boundary the transcript stream ran together: a full stop,
#: question mark or exclamation mark with NO space after it, sitting between a
#: lower-case letter and a capital one.
#:
#: Both sides of that sandwich are load-bearing, because a full stop with no
#: space after it is usually NOT a sentence boundary:
#:
#:   "3.5", "1,200.00"   digit before       -> not matched
#:   "U.S.A"             capital before     -> not matched
#:   "example.com/R"     lower-case after the dot -> not matched
#:   "no.then"           lower-case after   -> not matched. A missing capital
#:                       says the transcriber did not think this was a sentence
#:                       boundary either, and inserting a space would assert
#:                       something this function does not know.
#:
#: Deliberately conservative in that direction: a missed seam is a blemish in a
#: caption, while a space pushed into a number or a URL is a transcript that
#: says something the character did not.
_RUN_ON_SEAM = re.compile(r"(?<=[a-z])([.!?])(?=[A-Z])")


def _space_sentence_seams(text: str) -> str:
    """Put the space back where the transcript stream ran two sentences together.

    OBSERVED in the cleanest measured encounter — a quiet microphone, no
    barge-in, nothing else wrong with the turn:

        "The cleanest thing is I walk the client through it.I got the deck
         done last night"

    The agent's audio is fine; the caption is what is wrong. A turn's
    transcript arrives in chunks that are joined with no separator — correctly,
    because a chunk boundary usually falls mid-word — and when the bridge
    re-sends a fragment it can begin a chunk at a sentence boundary, which is
    where the space goes missing.

    _clean_agent_text's repeat pass does not catch this one and is right not
    to: the tail here is a PARAPHRASE of an earlier sentence rather than a copy
    of it, so dropping it would delete something the character said.

    Cosmetic for the participant, who has already heard the line. Not cosmetic
    for the rater, who reads these transcripts as the record of the encounter,
    nor for anyone coding them afterwards.
    """
    return _RUN_ON_SEAM.sub(r"\1 ", text or "")


def _resume_seam(buf: List[str], ev: dict) -> str:
    """The delta's text, with a space in front of it where a reply RESUMED.

    Transcript chunks within one reply are joined with nothing between them,
    correctly: a chunk boundary usually falls mid-word. The bridge marks the
    opening chunk of a reply as `first` (after a response.created, a cancel,
    a commit or a retry). When such a chunk lands in a buffer that already
    holds text, the boundary is not a chunk boundary but the seam between a
    reply the participant cut off and the gateway's continuation of it —
    cancel is inert on Gemini, so the continuation streams on into the same
    turn — and joining across it is how "Is the handoff fixed or notIt needed
    to be said" reached the record. _space_sentence_seams cannot repair that
    one: it only knows a seam by the punctuation at it.

    The other such boundary is `item_start`: the first chunk of a reply's
    second or later output item (issue #23). gpt-realtime-2.1 answers in two
    items often enough to matter, each a sentence of its own, and the wire
    puts nothing between them, so the caption and the record read
    "...for that.Six months is a start."

    Only at those boundaries, and only when both sides need it: a buffer that
    already ends in whitespace, or a chunk that begins with one or with
    punctuation, is left exactly as delivered.
    """
    text = ev.get("text") or ""
    if not ((ev.get("first") or ev.get("item_start")) and buf and text):
        return text
    tail = "".join(buf[-2:])
    if not tail or tail[-1].isspace() or not (text[0].isalnum() or text[0] in "\"'("):
        return text
    return " " + text


def _record_cancelled_output(store, agent_id, segment, ev: dict) -> None:
    """Write a bridge `cancelled_output` summary as cancelled_output_dropped.

    `text` is the transcript streamed after the cancel, `transcripts` the
    whole-line transcript frames that arrived after it (which usually repeat
    words already in the turn: the text runs ahead of the voice), `audio_ms`
    the voice that was not played. `late` marks frames that trailed the
    reply's own response.done."""
    store.event(
        "cancelled_output_dropped", agent_id=agent_id, segment=segment,
        where="bridge", response_id=ev.get("response_id"),
        audio_ms=ev.get("audio_ms"), audio_deltas=ev.get("audio_deltas"),
        text=ev.get("text") or "", transcripts=ev.get("transcripts") or [],
        frames=ev.get("frames"), late=bool(ev.get("late")),
    )


# On every brief, group and 1:1. See the note at the call site.
_LANGUAGE_RULE = (
    "\n\nLANGUAGE: The participant is speaking English. Always speak English, "
    "whatever language you think you heard."
)


class _MemberState:
    """Per-character pump state for hold-and-adopt turn taking."""

    def __init__(self) -> None:
        self.mode = "idle"        # idle | holding | held_done | live | discarding
        self.held: list = []      # [("audio", bytes) | ("text", str)]
        self.text: list = []      # live transcript deltas
        self.announced = False
        self.relayed_bytes = 0
        self.last_output_at = 0.0
        self.done_at = 0.0
        self.play_start: Optional[float] = None
        self.play_end: Optional[float] = None
        self.hold_id = None
        self.hold_started_at = 0.0
        # The hold's reply was cancelled by the suppression and the family
        # honours a cancel (the gpt route), so what is held is a fragment,
        # not a reply; adopt_member refuses it (ROOM_ADOPT_GUARD).
        self.cut_by_suppression = False
        # adopt_member refused this hold while it was still streaming: the
        # pump keeps the rest of that reply suppressed rather than splicing
        # it in when the floor arrives (see _pump_member).
        self.refused = False
        # Room memory hygiene (pipeline 2026-10-01a). `line_rid` is the reply
        # whose audio is on this turn's playback clock, so a cut and the
        # played set can name it; `memory_rid` is the hold's reply, from the
        # frame or the bridge, beside `hold_id` (which _pump_member compares
        # as it always did and is left exactly as it was).
        self.line_rid = None
        self.memory_rid = None

    def begin_hold(self, response_id=None) -> None:
        self.mode = "holding"
        self.held = []
        self.hold_id = response_id
        self.hold_started_at = time.time()
        self.cut_by_suppression = False
        self.refused = False

    def new_turn(self) -> None:
        """A reply is being announced to the page: its playback clock and
        text start from nothing. play_start used to be reset only in
        _announce (the adopt path), so on every other turn it kept the
        member's FIRST turn's start and heard_seconds grew across the
        encounter (159.5, 284.4 s in S4A 2026-09-23)."""
        self.relayed_bytes = 0
        self.play_start = None
        self.play_end = None
        self.text = []
        self.line_rid = None

    def hold(self, ev: dict) -> None:
        if ev["type"] == "agent_audio":
            self.held.append(("audio", ev["pcm"]))
        elif ev["type"] == "agent_transcript":
            # The bridge's whole reply so far, every item joined (see
            # _pump_events): it replaces the deltas held before it rather than
            # following them, or an adopted reply's text reads twice.
            self.held = [e for e in self.held if e[0] != "text"]
            self.held.append(("text", ev["text"]))
        else:
            self.held.append(("text", ev["text"]))

    def held_text(self) -> str:
        return "".join(c for k, c in self.held if k == "text")

    def held_seconds(self) -> float:
        return sum(len(c) for k, c in self.held if k == "audio") / 32000.0

    def take_held(self) -> list:
        held, self.held = self.held, []
        return held

    def drop(self, why: str = "") -> None:
        self.held = []
        self.mode = "idle"


_NULL_TIMER = NullTimer()


def _timer(owner):
    """The turn clock of `owner`, or one that records nothing. Through a
    getattr because several runner methods are exercised on bare test doubles
    that never had one; instrumentation must not be what breaks them."""
    return getattr(owner, "_timing", None) or _NULL_TIMER


# ── room memory hygiene (pipeline 2026-10-01a) ──────────────────────────────
#
# The runner's half: what was heard, and so what a room character's own
# conversation may keep (the bridge's half is in voice/realtime.py, see
# room_cut_memory). Module-level and reached through getattr, like _timer,
# because adopt_member, _cancel_stale_holds and _advance_play_cursor are
# exercised unbound on bare test doubles that have none of this state.

# The reasons for which a reply is deleted as never played. Should it begin to
# play after all (a stale hold the pump spliced in when the floor reached it),
# the deletion still waiting for its done is withdrawn (_mark_played).
_UNPLAYED_REASONS = ("hold_dropped", "rebrief_cancel", "unvoiced")

# How long past the transcript grace a cut kept for a finalize waits for one
# with the line's text before it is let go (_arm_cut_expiry).
_CUT_EXPIRY_MARGIN_S = 2.0


async def _memory_forget(owner, agent_id, rid, *, reason="hold_dropped",
                         why="", text=None) -> Optional[str]:
    """Delete reply `rid` from `agent_id`'s conversation: it was never
    played. Returns the bridge's answer ("sent", "deferred", ...), None when
    nothing was asked. Never raises; a double without the runner's memory
    state is left alone."""
    fn = getattr(owner, "_forget_unplayed", None)
    if fn is None or not rid:
        return None
    try:
        return await fn(agent_id, rid, reason=reason, why=why, text=text)
    except Exception:  # noqa: BLE001 - memory hygiene must never cost a turn
        return None


def _mark_played(owner, agent_id, rid) -> None:
    """Note that reply `rid`'s audio has begun to reach the page: from here
    on it was heard, and is never deleted as unplayed. An unplayed-deletion
    already requested for it and still waiting is withdrawn, and said so."""
    played = getattr(owner, "_played_rids", None)
    if played is None or not rid or rid in played:
        return
    played[rid] = time.time()
    while len(played) > 256:
        played.pop(next(iter(played)))
    handled = getattr(owner, "_memory_handled", None) or {}
    reason = handled.get(rid)
    if reason not in _UNPLAYED_REASONS:
        return
    try:
        room = getattr(owner, "room", None)
        rt = room.session_for(agent_id) if room is not None else None
        cancel = getattr(rt, "cancel_memory_op", None)
        withdrawn = bool(cancel(rid)) if cancel is not None else False
        if withdrawn:
            handled.pop(rid, None)
        owner.session.store.event(
            "member_memory_skipped", agent_id=agent_id,
            segment=getattr(owner, "segment", None), response_id=rid,
            reason=reason,
            why="played_after_request" if withdrawn else "played_after_delete")
    except Exception:  # noqa: BLE001 - never on the audio path's account
        pass


def _heard_share(text: str, heard_s: float, total_s: float) -> tuple:
    """(heard_text, heard_words, words): playback_cut's own share of a line's
    words for `heard_s` of its `total_s` on the playback clock, with "…"
    when the tail was cut. The formula _cut_last_played has always written."""
    words = (text or "").split()
    n = (len(words) if total_s <= 0
         else min(len(words), int(len(words) * heard_s / total_s)))
    return (" ".join(words[:n]) + ("\u2026" if n < len(words) else "")), n, len(words)


def _memory_turn_fields(response_id: Optional[str], plan: dict) -> dict:
    """assistant_turn's memory hygiene fields (pipeline 2026-10-01a): the
    reply, what the character kept of it ("whole", or "replaced" by /
    "deleted" for want of the heard words) and what the others were told
    ("generated", "heard", "none"), as decided when the turn is written;
    `memory_text` the words kept and `told_text` the words told, from the
    playback clock (`memory_estimate` says how)."""
    return {"response_id": response_id, "memory": plan["memory"],
            "told": plan["told"],
            **({"memory_text": plan["mem_text"]}
               if plan["memory"] == "replaced" else {}),
            **({"told_text": plan["told_text"]}
               if plan["told"] == "heard" else {}),
            **({"memory_estimate": plan["estimate"]}
               if plan["cut"] is not None else {})}


def _cut_share(text: str, reason: Optional[str], heard_s: float,
               total_s: float) -> tuple:
    """_heard_share for a cut's line, except a line queued behind the one
    cut (`cut_queued`): the page dropped it before any of it played, so
    nothing of it was heard, whatever its length on the clock."""
    if reason == "cut_queued":
        words = len((text or "").split())
        return ("\u2026" if words else ""), 0, words
    return _heard_share(text, heard_s, total_s)


def _accepts_kw(fn, name: str) -> bool:
    """Whether `fn` takes keyword `name`, as _ask_again asks of a bridge that
    may be a test's fake."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _reply_end(ev: Optional[dict]) -> dict:
    """How the gateway itself says a reply ended, for assistant_turn.

    From the bridge's response_done (RealtimeVoiceSession._done_info). Record
    only: `cap_truncated` is the session's max_output_tokens running out
    mid-line (issue #23), and it is deliberately NOT a retry reason — the
    line was delivered as generated, and re-asking would speak it twice.
    None/False where no response_done closed the turn (a barge-in closes it
    first; a held reply adopted after its done has lost it).
    """
    ev = ev or {}
    return {
        "cap_truncated": bool(ev.get("cap_truncated")),
        "response_status": ev.get("response_status"),
        "status_reason": ev.get("status_reason"),
        "output_items": ev.get("output_items"),
        "output_tokens": ev.get("output_tokens"),
    }


def _clean_agent_text(text: str) -> str:
    """Collapse transcript repeats the bridge sometimes delivers.

    The audio plays once, but the output transcript can arrive twice: either
    the whole turn doubled ("It's a slippery slope.It's a slippery slope.")
    or an earlier sentence, or the start of one, re-sent at the end. Raters
    read this text, so drop the copy. Comparison ignores case and
    punctuation, since the two copies often differ by a comma; a character
    genuinely repeating themselves in different words is left alone.

    The seam repair runs FIRST, and the order matters in both directions. The
    whole-turn double above is detected on a seam with or without a space at
    it, so spacing first cannot hide a repeat; and the trailing-fragment pass
    splits on sentence boundaries, which is a split a run-on seam defeats — the
    two halves arrive as one part and the repeat is never seen.
    """
    t = _space_sentence_seams(text or "").strip()
    n = len(t)
    if n < 20:
        return t
    # Whole-turn double, with or without a space at the seam.
    for k in range(min(n - 1, n // 2 + 4), max(0, n // 2 - 5), -1):
        a, b = t[:k].strip(), t[k:].strip()
        if a and _norm_speech(a) == _norm_speech(b):
            return a
    # Trailing sentence or fragment that already appeared earlier in the turn.
    parts = [x for x in re.split(r"(?<=[.!?])\s*", t) if x]
    changed = False
    while len(parts) > 1 and len(parts[-1]) >= 20:
        tail = _norm_speech(parts[-1])
        head = _norm_speech(" ".join(parts[:-1]))
        if tail and tail in head:
            parts.pop()
            changed = True
        else:
            break
    return " ".join(parts) if changed else t


def _script_mismatch(text: str) -> bool:
    """True when the transcript is mostly non-Latin script.

    The gateway transcriber occasionally mis-detects the language and
    transliterates English speech into another script (Devanagari has been
    seen: "रिवर्स टीम" for "Rivera's team"). The model still understood the
    audio; only the caption is wrong. Language hints in session.update are
    accepted and ignored, so this is detected after the fact.
    """
    letters = [c for c in text if c.isalpha()]
    if len(letters) < 6:
        return False
    latin = sum(1 for c in letters if c.isascii())
    return latin / len(letters) < 0.5


_SAYS_MARKER = re.compile(
    r"^\s*(?:\[[^\]]{1,40}\s+says\]:|\(Context, not for you to repeat:|"
    r"[A-Z][a-z]+\s+(?:just\s+)?(?:says|said)(?:\s+out\s+loud(?:\s+to\s+the\s+group)?)?:)\s*"
)


def _strip_context_echo(text: str, told: list) -> str:
    """Drop parroted colleague-context from a reply.

    Seen on the native-audio route: Alex opened with '[Jordan says]: It's
    fine. Everything's fine. What do you need to discuss?' before answering.
    The room knows exactly what it told him, so any sentence of the reply
    that also appears in a recently injected line is removed, along with a
    leading 'X says:' marker.
    """
    t = (text or "").strip()
    # Marker anywhere in the reply (the model sometimes narrates a colleague
    # mid-line, or invents a note in our own format): remove the marker and
    # the quoted or single sentence it introduces.
    # The closing `"` and `)` are optional and ORDERED, because the room's own
    # note nests one marker inside another: `(Context, not for you to repeat:
    # Priya just said out loud to the group: "We slipped.")` is precisely what
    # GroupRoom.tell injects, and it is the shape a model parrots most often.
    # The alternation stops at the INNER sentence's full stop, so without a
    # place for the quote and the bracket to go the reply was recorded starting
    # `") Right, so...` \u2014 the note stripped and its punctuation left behind.
    # Live rooms on 2026-09-17 also produced the paraphrases "(Context, not
    # meant for you to repeat:", "(Alex speaks again: ..." and "(Casey just
    # said "Sorry..." with no colon, so the marker takes those too; a note
    # that is opened and never closed is then the whole reply, and comes off
    # whole (see _strip_narration for the unterminated case).
    t = re.sub(
        r"(?:\[[^\]]{1,40}\s+says\]:|\(Context,?\s+not\s+(?:meant\s+)?for\s+you\s+to\s+repeat:|"
        r"\b[A-Z][a-z]+\s+(?:speaks\s+again|(?:just\s+)?(?:says|said)(?:\s+out\s+loud(?:\s+to\s+the\s+group)?)?)"
        r"(?::|(?=\s*[\"\u201c])))"
        r"\s*(?:\"[^\"]*\"?|\u201c[^\u201d]*\u201d?|[^.!?]*[.!?])[\"\u201d]?\s*\)?\s*",
        " ", t,
    ).strip()
    t = re.sub(r"\s{2,}", " ", t)
    # A note that was opened and never closed leaves only its bracket behind.
    if re.fullmatch(r"[\(\[\"\u201c\)\]\s]*", t):
        t = ""
    if not told or not t:
        return t
    told_norm = " ".join(_norm_speech(x) for x in told)
    kept = []
    for sent in [x for x in re.split(r"(?<=[.!?])\s+", t) if x]:
        n = _norm_speech(sent)
        if len(n.split()) >= 2 and n in told_norm:
            continue
        kept.append(sent)
    return " ".join(kept).strip().strip('"').strip()


def _strip_narration(text: str) -> str:
    """Drop a narrated lead-in from a reply: a leading (...) or [...] block.

    '(Casey pauses.) I agree' is still a spoken reply, so the block comes off
    and the speech stays. Two shapes seen live on the native-audio route on
    2026-09-17 that the balanced rule alone missed: a note the model opened
    and never closed ('(Context, not meant for you to repeat:' and nothing
    after it; '(Alex speaks again: "You can say that again...' running to the
    end), and a 1:1 opener narrating the scene ('(The meeting has ended. Alex
    and Casey have left.) I stopped doing the second pass...'). An unterminated
    note is the whole reply unless a quoted line inside it closes and speech
    follows the quote.
    """
    t = (text or "").strip()
    m = re.match(r"^\s*[\(\[][^\)\]]{3,240}[\)\]]\s*", t)
    if m:
        return t[m.end():].strip()
    if t[:1] in "([" and not re.search(r"[\)\]]", t):
        q = re.search(r'["\u201c][^"\u201d]*["\u201d]\s*\)?\s*', t)
        if q and q.end() < len(t):
            return t[q.end():].strip()
        return ""
    return t


# A name slot: a capitalised word, matched case-SENSITIVELY inside a pattern
# that is otherwise case-insensitive. Under the old blanket re.I the slot
# matched any word, so "That's for you to set.", "Go ahead and tell me..." and
# "You asked me for a number..." read as deferrals and were blanked from the
# record although the participant heard them (fix plan #23 (a) 7). "That's
# for" now also needs a name after it; alone it matched every "that's for".
_NAME = r"(?-i:[A-Z][a-z]+)"
_DEFERRAL = re.compile(
    r"^\s*(?:i['\u2019]ll|i will|i['\u2019]m|i am|let me)\s+(?:"
    r"(?:wait|hold(?:ing)?)\s+(?:for|on|to hear|and hear|and let)\s+(?:what\s+)?(?:" + _NAME + r"(?:\s+(?:answers|speaks|finishes|responds|to|says|has|is)\b|\s*[.!?,]|\s*$)|others?\b|them\b|everyone\b)"
    r"|(?:stay|keep)\s+quiet\b|hang back\b|sit this one out\b|pass on (?:this|that)\b"
    r"|let\s+(?:" + _NAME + r"|others?|them)\s+(?:answer|speak|go|respond|finish|take|start)\b"
    r"|leave\s+(?:it|that|this)\s+to\s+" + _NAME + r"\b"
    r"|not\s+answering\s+that\b)"
    r"|^\s*(?:go ahead|over to),?\s+" + _NAME + r"\b"
    r"|^\s*after\s+" + _NAME + r"\s+(?:answers|speaks|finishes|responds)\b"
    r"|^\s*you asked\s+" + _NAME + r"\b"
    r"|^\s*that(?:['\u2019]s| is)\s+(?:for\s+" + _NAME + r"|" + _NAME + r"['\u2019]s)\b",
    re.I,
)


def _is_deferral(text: str) -> bool:
    """A character announcing it will wait for someone else instead of
    speaking or staying quiet: 'I'll wait for Casey to answer.', 'I'll wait
    and hear what Jordan says.' The gpt route produces these when granted the
    floor on a turn addressed to another character; they are turn-taking
    narration, not a line, and read as filler to the participant.

    A match is a classification, not a deletion: the callers blank the line
    only when none of its audio reached the participant (see
    _keep_deferral), because a spoken deferral is still something the
    participant heard and answered."""
    t = (text or "").strip()
    if not t or len(t) > 240:
        return False
    first = re.split(r"(?<=[.!?])\s+", t, maxsplit=1)[0]
    return bool(_DEFERRAL.match(first))


def _keep_deferral(audio_ms: int) -> bool:
    """Whether a reply _is_deferral matched keeps its text in the record.

    Blanked only when no audio of it was relayed (audio_ms 0): then it was
    narration nobody heard, as before. A deferral with audio keeps its text
    and is flagged `deferral` on the turn, because blanking it wrote
    transcript_missing ("the character spoke and no transcript arrived") over
    a line the participant had just heard. DEFERRAL_BLANK_AUDIBLE=1 blanks
    audible ones too (the pre-2026-09-23f rule). Either way the text is in a
    deferral_output event with `kept`."""
    return audio_ms > 0 and not _realtime.deferral_blank_audible()


def _is_stage_direction(text: str) -> bool:
    """'[Priya remains quiet.]' or '[Silence]': the model narrating instead of
    speaking. Treated as no reply; the native-audio route does this sometimes."""
    t = (text or "").strip()
    return bool(t) and t.startswith(("[", "(", "*")) and t.endswith(("]", ")", "*")) and len(t) < 80


def _norm_speech(text: str) -> str:
    """Lowercase, strip punctuation: comparable across transcriber quirks."""
    return " ".join("".join(c if c.isalnum() or c.isspace() else " "
                            for c in text.lower()).split())


_ADDRESS_SPLIT = re.compile(
    "[,;:—–]|[.!?…]+|[^\\s,;:.!?—–…]+")


def _address_tokens(text: str) -> List[str]:
    """`text` as _norm_speech words, with its commas (",") and sentence ends
    (".") kept: what _named_in reads an address from."""
    out: List[str] = []
    for chunk in _ADDRESS_SPLIT.findall(text or ""):
        if chunk[0] in ",;:—–":
            out.append(",")
        elif chunk[0] in ".!?…":
            out.append(".")
        else:
            out.extend(_norm_speech(chunk).split())
    return out


ECHO_WINDOW_SECONDS = 3.0


def _is_echo(user_norm: str, agent_norm: str) -> bool:
    """True when the participant 'turn' is a replay of an agent's recent line.

    With the mic open while agents speak, echo of the playback can come back
    transcribed as participant speech. The test used to be set containment over
    four words or more, and that is far too loose for what it guards. A
    participant who mirrors the character back — "so the decision is already
    made?", "we should push it back" — reuses the character's own vocabulary in
    their own order, scored over 0.8 on containment, and was deleted from the
    record while their voice stayed in user_audio.wav. Mirroring and
    checking-understanding are precisely the behaviours several ESCI items exist
    to observe, so this asks for what playback echo actually looks like rather
    than for vocabulary overlap.

    A SINGLE longest matching block was the first attempt at that and was too
    brittle in the other direction: one word inserted, dropped or mis-heard in
    the middle of a re-transcribed echo — which is what a transcriber does to
    speaker playback more often than not — halves the longest run, scores 0.53,
    and the character's own sentence sails through as participant speech. So
    measure ALL of difflib's matching blocks instead. They are non-overlapping
    and monotonically increasing in both sequences, so order is still enforced;
    requiring each run to be at least two words keeps scattered single-word
    vocabulary overlap (which is exactly what paraphrase produces) from counting.

    Two coverages are then required, and the second is what keeps mirroring
    safe:

    * of the PARTICIPANT utterance — it is almost entirely the agent's words, so
      there is no content of the participant's own in it;
    * of the AGENT line — it is almost the whole line, not a fragment of it.
      Playback echo is a replay of an utterance; a participant checking their
      understanding quotes a PART of it back and adds their own frame
      ("Wait, the decision is already made and there is no budget this cycle?"
      covers 92% of itself but only 63% of the line it quotes). Without this
      second test that turn is suppressed, which is the deletion this guard was
      rewritten to stop.

    Anything under eight words is left alone entirely, because at that length
    echo and paraphrase are indistinguishable.
    """
    if not user_norm or not agent_norm:
        return False
    uw, aw = user_norm.split(), agent_norm.split()
    if len(uw) < 8:
        return False
    covered = sum(
        b.size for b in difflib.SequenceMatcher(None, uw, aw).get_matching_blocks()
        if b.size >= 2
    )
    return covered / len(uw) >= 0.85 and covered / len(aw) >= 0.85


# How much of a lost line has to come back in the retried one for the retry
# to count as having RECOVERED it (see _note_retry_outcome). On the retries
# that fired live, a genuine re-speak scores 0.8-1.0 and a line that answers
# the nudge instead ("I said understood", "I didn't say anything") 0.3-0.5.
RETRY_RECOVERED_OVERLAP = 0.6

_WORD_CHARS = re.compile(r"[a-z0-9']+")


def _word_overlap(lost: str, got: str) -> Optional[float]:
    """Share of the distinct words of `lost` that appear in `got`; None when
    `lost` has no words to look for."""
    want = set(_WORD_CHARS.findall((lost or "").lower()))
    if not want:
        return None
    have = set(_WORD_CHARS.findall((got or "").lower()))
    return round(len(want & have) / len(want), 3)


def _turn_meta(ev: dict) -> dict:
    """The bridge's account of the commit a user_transcript came from, as
    _record_user_turn's keywords (see RealtimeVoiceSession._tag_commit). A
    bridge that says nothing (Gemini's own commits, a fake) leaves every one
    at its default, which is the behaviour before the fields existed."""
    return {"garbled": bool(ev.get("garbled")), "item_id": ev.get("item_id"),
            **({"room_sequence": ev["room_sequence"]}
               if "room_sequence" in ev else {}),
            "probe": bool(ev.get("probe")), "replay": bool(ev.get("replay")),
            "voiced_ms": ev.get("voiced_ms"),
            "voiced_span_ms": ev.get("voiced_span_ms"),
            "committed_at": ev.get("committed_at"),
            "spoken_at": ev.get("spoken_at"),
            "pcm": ev.get("pcm"), "check": ev.get("check"),
            "confidence": ev.get("confidence")}


def _routing_text(texts: List[str]) -> str:
    """What a room turn routes on, from the utterances no turn has routed on
    yet (_take_unrouted): all of them in order, or the latest alone with
    ROOM_MERGE_QUEUED_TURNS off."""
    if len(texts) <= 1:
        return texts[0] if texts else ""
    return " ".join(texts) if _realtime.merge_queued_turns() else texts[-1]


def _history_key(history: list) -> list:
    """The part of the shared history the director reads (director's
    _format_transcript: who, what, and whether a short line reaches it), to
    tell whether a speculative route was asked what the real one would be."""
    return [(e.get("speaker"), e.get("text"), bool(e.get("low_confidence")),
             bool(e.get("names_cast")), bool(e.get("to_director")))
            for e in history]


async def _await_transcript(buf: List[str], grace: float,
                            poll: float = 0.15,
                            stop=None, settled=None) -> None:
    """Wait for a turn's transcript to SETTLE, not merely to start arriving.

    The gateway can deliver transcript events after response.done, which is the
    whole reason a grace period exists. Both finalizers used to wait only for
    the buffer to become non-empty, so a transcript that streamed in after
    response.done ended the wait on its first chunk: the turn was recorded as
    "Great," with transcript_missing False, the remaining chunks were left in
    the buffer to be glued onto the front of the character's next turn, and the
    director then routed the room on the fragment. One reply became two turns,
    both of them wrong, and nothing in the record said so.

    So stop on quiescence instead. Quiescence has to be measured two ways that
    the first version of this got wrong:

    * As a DURATION of silence proportional to the grace, not a fixed count of
      polls. Two consecutive 0.15 s polls is ~0.30 s no matter what
      TRANSCRIPT_GRACE_SECONDS says, so a transcript streaming at half-second
      intervals — comfortably inside the 3 s budget the caller asked for — was
      declared settled after its first chunk. The turn was recorded as "Great,"
      with transcript_missing False and the rest of the line appended to a
      buffer the finalizer had already read and cleared. That is worse than the
      misplacement it replaced: the text did not move to the next turn, it
      disappeared.
    * On the CONTENT, not on len(buf). The gateway's authoritative whole-line
      `agent_transcript` is applied as `buf[:] = [text]`, which leaves the
      length unchanged, so a length-only watch cannot see the single most
      important event of the wait and would time its silence from the last
      delta instead — discarding the complete line the gateway supplied.

    An empty buffer never settles — there is nothing to be stable about — so a
    turn whose text truly never arrives still costs the full grace and is still
    marked transcript_missing.

    Quiescence is an INFERENCE that the stream has ended, and it costs what an
    inference costs: the window has to be long enough that a normally-paced
    stream is never cut in half, so a turn whose transcript was already complete
    was still held for ~1.1 s at the default grace. That was paid on every agent
    turn of every encounter, before _finalize_turn/_finalize_member_async send
    assistant_done — and static/v2.html keeps the "still speaking" cue up until
    that frame arrives, so the participant heard a character stop talking and
    then sat through a second of nothing. In a room the floor and the next
    speaker wait on the same signal, so it was paid per speaker per turn.

    `settled` (an asyncio.Event, or None) removes the inference where the
    gateway has already answered the question. It is set when the gateway's own
    end-of-transcript event has landed for THIS turn — the authoritative whole
    line, applied as `buf[:] = [text]` (see _pump / _pump_member) — which says
    the transcript stream is over. There is then nothing to be quiet about and
    the wait returns at once. A gateway that sends only deltas and never that
    event simply never sets it, and pays the full window as before: the fast
    path is opt-in evidence, never an assumption.

    Do NOT try to infer the same thing from the buffer being non-empty on entry.
    The whole line routinely arrives AFTER response.done — that is what the
    grace period is for — so a short settle window on a buffer that already
    holds the first delta returns "Great," and throws the rest of the line away,
    which is B25/R3 exactly.

    `stop` (an asyncio.Event, or None) ends the wait early. The caller sets it
    once a NEW reply has demonstrably begun: from that moment this turn's
    transcript is not coming, and every further second of waiting is a second in
    which the next reply's text can be taken for this one's.
    """
    deadline = time.time() + grace
    # Long enough that a normally-paced stream is never cut in half, short
    # enough that a settled turn is not held for the whole budget.
    quiet = min(grace / 3.0, 1.0)
    last_snapshot = None
    last_change = time.time()
    while True:
        if settled is not None and settled.is_set():
            # The gateway has said the transcript is complete. Waiting longer
            # cannot add anything of this turn's and can only capture the next
            # reply's.
            return
        if stop is not None and stop.is_set():
            return
        if time.time() >= deadline:
            return
        snapshot = tuple(buf)
        if snapshot != last_snapshot:
            last_snapshot = snapshot
            last_change = time.time()
        elif snapshot and time.time() - last_change >= quiet:
            return
        await asyncio.sleep(poll)
# redact_key goes on every gateway-derived string that leaves this process. Two
# live-gateway exceptions carry the credential verbatim: a 401 body that echoes
# back the key it was sent, and a key pasted wrapped across two lines, which the
# header parser rejects by quoting the whole Authorization value into its
# message. Everything written below is permanent or public — events.jsonl ships
# whole in the per-session download.zip and is mirrored to CloudWatch, and the
# participant's socket is outside this process entirely — so a bare str(exc)
# here puts a live credential into the IRB record. See llm.redact_key.
from .llm import provenance, redact_key
from .group_room import SCRIBE_ID, GroupRoom
from .room_hearing import HearingTurn
from .room_hearing_texts import ROOM_RULE_CASCADE
from .voice.realtime import RealtimeVoiceSession, SilenceDetector
# The per-family answers origin/main reached for by model name. They read
# REALTIME_FAMILIES now (see server/voice/realtime.py), so the room, the runner
# and the bridge all get the same answer from the same table.
from .voice.realtime import (accepts_text_items, autofire_wait_for_model,
                             is_openai_realtime, member_tools_allowed,
                             relays_colleagues_as_text)
# The module, not just the names, because REALTIME_MODEL is what selects every
# piece of per-family behaviour below and it has to be readable at call time
# rather than frozen into this module at import.
from .voice import realtime as _realtime
from .voice import transcript_gates as _gates
# The one check that can tell a line the participant HEARD from a line the
# record merely says was spoken. See server/voice/turn_audio.py.
from .voice import turn_audio
# A participant line that may be the transcriber's invention, heard again
# (pipeline 2026-09-30a; gpt route). See _speech_check.
from . import speech_check as _speech_check
from . import switch_check

if TYPE_CHECKING:
    from fastapi import WebSocket

    from .session import Session


# ── the voice a realtime session may be given ──────────────────────────────
#
# There used to be one field, `voice_id`, shared by the v1 ElevenLabs cascade
# and the realtime path, and that is how a group scenario's ElevenLabs id
# ("9BWtsMINqrJLrRacOk9x", see scenarios/g1..g5) came to be sent as the voice of
# a speech-to-speech session. It is not a harmless mismatch. A voice the model
# does not know takes the WHOLE session.update down with it, and the session
# then runs on whatever persona the gateway starts with. Probed against the
# Cornell gateway on 2026-09-10, one socket per case:
#
#   gpt-realtime-2.1          voice="9BWtsMINqrJLrRacOk9x"
#       -> error invalid_value on session.audio.output.voice, and NO
#          session.updated: the character brief never landed, so the actor
#          answers the participant as a stock assistant.
#   nto.gemini-live-2.5-flash  voice="9BWtsMINqrJLrRacOk9x"
#       -> no error frame at all, and still NO session.updated. The same loss,
#          with nothing on the wire to notice it by.
#
# The same probe with voice="Puck" acked on Gemini and was refused by gpt, and
# with voice="alloy" acked on gpt and not on Gemini: the rosters are disjoint,
# so a voice is only ever correct with respect to a model. Hence a roster, and
# hence membership of it — not the shape of the string — is what decides
# whether a scenario's voice may be used. An ElevenLabs id is in neither
# roster, so it cannot reach a session.
#
# The rosters themselves are NOT repeated here. Per-model behaviour lives in
# one named table — REALTIME_FAMILIES in server/voice/realtime.py — so that
# somebody choosing REALTIME_MODEL can read what that choice implies in a
# single place, with the evidence for each claim beside it. The two functions
# below are this module's only door onto that table, and the runner asks no
# other question about which model it is on.


# THE UNANSWERED LINE. The participant's own audio since the last transcript
# the gateway returned, kept so it can be put in front of the model again
# when the gateway drops a turn — a create it ignored (reply_missing), or
# the line in flight when the gateway died under the encounter. Measured
# live (2026-09-14, second hesitant round): every 1:1 encounter past ~90 s
# hit a gateway that went silent for good and dropped the socket 22-38 s
# later; the participant's last line ("Okay." / "Sure, I'll look at it
# later") was never transcribed, never answered, and the page told them to
# say it again. Bounded in seconds of raw audio; the replay itself is
# compacted (silences collapsed, see _replay_speech) and capped shorter.
REPLAY_KEEP_S = float(os.getenv("REPLAY_KEEP_S", "45"))
REPLAY_MAX_S = float(os.getenv("REPLAY_MAX_S", "30"))
REPLAY_PAUSE_MS = int(os.getenv("REPLAY_PAUSE_MS", "600"))
REPLAY_MIN_SPEECH_MS = int(os.getenv("REPLAY_MIN_SPEECH_MS", "300"))
# How much of a room member's reply is held back while it is being suppressed
# for lack of the floor, so that a floor grant arriving mid-reply can relay
# the line from its first word rather than from wherever the grant landed.
HELD_AUDIO_MAX_S = float(os.getenv("HELD_AUDIO_MAX_S", "20"))


def realtime_model() -> str:
    """The model every RealtimeVoiceSession in this process will open on.

    Read off the bridge module at call time rather than off a live session: the
    voice for a character has to be resolved BEFORE the session that will carry
    it exists, and a half-built session's `model` is not an answer.
    """
    return getattr(_realtime, "MODEL", "") or ""


def realtime_voices(model: Optional[str] = None) -> List[str]:
    """The voices `model` accepts, in the order characters are cast into them.

    Empty for a model the table does not cover, so that a character resolves to
    no voice at all and the refusal happens where it can say something useful —
    require_capabilities, at connect, naming the model and the table it is
    missing from — rather than here, inside a turn, as a KeyError.
    """
    caps = _realtime.capabilities_for(model or realtime_model())
    return list(caps.voices) if caps is not None else []

# The actor holds this tool and its brief at the same time, and the brief says
# "Do not wrap it up early, and never end it yourself unless told to." The old
# description invited exactly what the brief forbids — "reached its natural end,
# the matter has been addressed" — so the actor was handed both rules and
# neither won reliably. Under-calling stalls a segment until the pacing gate
# moves it; over-calling truncates a scored interaction the moment the argument
# feels settled, which is routinely several beats before the beats are spent.
# Both failures are silent in the record.
#
# So the two are made to say ONE thing: the only event that ends a segment is
# the other person ending it — which is what "unless told to" means in
# practice, so the tool no longer contradicts the brief. The description names
# the three temptations it must refuse rather than leaving them to inference.
END_SEGMENT_TOOL = {
    "type": "function",
    "name": "end_conversation",
    "description": (
        "Call this only when the other person has ended the conversation: they "
        "have said goodbye, said they are done, or walked away. Never call it "
        "because the matter feels resolved, because there is a pause, or "
        "because you have nothing more to add. Do not mention the tool."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}


class RealtimeVoiceSessionRunner:
    """One participant working through a scenario as consecutive 1:1 conversations.

    A scenario's cast is played in order, one character at a time, e.g. S1 is
    the instigating colleague first, then the peer. Each character gets its own
    persona, voice, and brief; the actor signals the end of its conversation
    with a tool call, and the runner re-briefs the session as the next
    character. Characters never share a turn, which is what the study design
    calls for and what keeps each segment cleanly attributable.
    """

    def __init__(self, session: "Session", ws: "WebSocket"):
        self.session = session
        self.ws = ws
        # An encounter is a sequence of interactions, each with its own mode
        # and its own cast slice. Segment indexes interactions, NOT the cast:
        # S2 has one agent across two interactions, and S3's second interaction
        # is a series of two one-on-ones.
        self.segment = 0
        self.cast = list(session.scenario.cast)
        self.interactions = list(getattr(session.scenario, "interactions", []) or [])
        self._series_idx = 0
        self.agent = self._resolve_agents()[0]
        self.agent_id = self.agent.id
        self.rt: Optional[RealtimeVoiceSession] = None
        self.vad = SilenceDetector()
        # The runner's own end-of-turn silence is raised to the family's
        # measured window (REALTIME_FAMILIES, the gemini row): with the gateway
        # told to wait 1500 ms through a lost participant's mid-thought pause
        # and the runner still committing at 900 ms, the runner was the thing
        # that split the turn — "I need more context. [900 ms] What do you
        # mean?" committed as two turns, answered twice. The env floor
        # VAD_SILENCE_MS still applies where it is the larger; the gpt row
        # asks for nothing and keeps the runner's own bar.
        # ms of sub-bar audio still to hear before a 1:1 turn end the VAD has
        # marked is acted on; None when no turn end is being held. See
        # _end_of_turn_confirm_ms and the turn_ended branch of _client_to_model.
        self._turn_end_pending_ms: Optional[float] = None
        # True from a room turn being spawned until it has the participant's
        # transcript to route on. A second turn_ended inside that window (the
        # runner's bar firing inside a mid-thought pause, then again at the
        # real end) must not spawn a second routing of the same turn.
        self._group_turn_waiting = False
        # Edge-latch on the VAD's barge-in gate: one cancellation per stretch of
        # participant speech, not one per frame of it. See _client_to_model.
        self._was_barging = False
        # The interaction's `opening:` framing, folded into the CONNECT-TIME
        # brief on a family whose row says a mid-session session.update is
        # inert (see _fold_opening). Cleared once the actor has spoken under
        # it. `_opening_agent` scopes it to one member of a room.
        self._opening_note = ""
        self._opening_agent: Optional[str] = None
        # How many 1:1 gateway sessions this encounter has rebuilt after the
        # GATEWAY closed one (see _reconnect_after_gateway_close).
        self._reconnects = 0
        # Participant utterances recorded so far, numbered on the frame the
        # page gets so two fragments of one thought are two numbered lines.
        self._user_utterances = 0
        # Audio actually RELAYED to the participant for the 1:1 turn now
        # speaking. Counted at the point of delivery, because that is the only
        # place the question "did they hear this line?" has an answer — the
        # transcript is whole whatever happens, and so is the assistant WAV.
        # See server/voice/turn_audio.py.
        self._turn_audio_bytes = 0
        # When the 1:1 reply now (or last) speaking began; see _withdraw_reply.
        self._agent_turn_began_at = 0.0
        self._closed = False
        self._agent_text: List[str] = []
        # The buffer of a 1:1 turn that has had its response.done but whose
        # transcript may still be arriving. See _take_turn_buffer.
        self._settling_text: Optional[List[str]] = None
        # Index into _settling_text at which LATE deltas start — text that
        # arrived after that turn's response.done and is therefore only
        # provisionally its own. See _transcript_target and _pump's agent_audio.
        self._settling_late_from: Optional[int] = None
        # Set when a new reply demonstrably begins, to end the settling turn's
        # grace wait at that instant instead of letting it run on and consume
        # the new reply's transcript.
        self._settling_stop: Optional[asyncio.Event] = None
        # Set once the gateway's own end-of-transcript event has landed for the
        # settling turn: its transcript is complete and its grace wait has
        # nothing left to wait for. See _await_transcript.
        self._settling_settled: Optional[asyncio.Event] = None
        # The same fact for the turn that is still SPEAKING — the whole line
        # usually arrives before response.done, i.e. before there is a settling
        # turn or a gate to set. _take_turn_buffer carries it across.
        self._agent_line_settled = False
        self._turn_started_at: Optional[float] = None
        # Where each agent turn's latency went, stage by stage, and when the
        # page actually played it (turn_timing / play_start / play_end; see
        # server/turn_timing.py). Driven from _send/_send_bytes for the
        # character's side, so every path that opens a turn on the page is
        # covered by the same frame the page itself counts turns by.
        self._timing = TurnTimer(session.store)
        # client_audio_settings frames accepted from this socket; see
        # _handle_client_command. Bounded so a page cannot fill the trail.
        self._client_audio_reports = 0
        self._speaking = False
        # One participant-visible notice per reply for faults the session
        # survived (a discarded corrupt audio chunk). Every one of them is still
        # recorded; see _pump's error branch.
        self._transient_error_notified = False
        # The console's half of that same restraint, which it did not have:
        # (source, message) -> the frame already sent for this burst and how
        # many identical ones have been counted since. Source alone ("model",
        # "room:<id>", "scribe") is not the key, because two DIFFERENT faults
        # on one stream are not repeats of each other. The first goes out at
        # once, the total goes out when the burst ends. See
        # _encounter_event_soon and _flush_console_repeats.
        self._console_repeats: dict = {}
        # Every console frame dispatched off a pump, held for as long as it
        # takes to send. Session.spawn_auto_steer keeps its tasks in a set for
        # the same reason: the loop holds only a weak reference to a bare
        # ensure_future handle, and a frame collected mid-send is a failure
        # report that vanished with nothing to say it ever existed.
        self._console_tasks: set = set()
        # Scene note for a session carried across an interaction boundary (see
        # _continuation_note). Held here rather than concatenated onto the one
        # re-brief at the boundary, because nothing speaks at a boundary: the
        # brief that actually reaches the actor is the NEXT one, and that one
        # rebuilds the instructions from scratch. Cleared once the actor has
        # produced a turn under it.
        self._scene_note = ""
        # Group rooms: several characters share one realtime session, taking
        # turns. Only one can hold the audio stream at a time, so the director
        # picks an order and each speaker is served in sequence.
        self._scenario_is_group = session.is_group
        self.director = getattr(session, "director", None) or (
            Director(session.scenario) if session.is_group else None
        )
        self._response_done = asyncio.Event()
        self._last_user_text = ""
        self._last_user_norm = ""
        self._last_user_at = 0.0
        # Participant-turn integrity (issues #21, #24). Whether the last
        # recorded turn was low_confidence (steering_pair carries it); every
        # participant transcript that has arrived, suppressed or not (what a
        # room's routing wait and scribe watchdog count, and what tells a
        # replay's transcript from a second copy); the value of that count
        # when the last replay went out, None when none is outstanding; the
        # recorded utterances no room turn has routed on yet, in order (see
        # _take_unrouted); and the last INPUT_PREROLL_MS of participant audio,
        # re-sent after a restart_input.
        self._last_user_low_confidence = False
        self._transcripts_arrived = 0
        self._replay_marker: Optional[int] = None
        self._turn_end_arrivals: Optional[int] = None
        self._turn_end_speech_began: Optional[float] = None
        self._unrouted_user_texts: List[str] = []
        self._last_unrouted_at = 0.0
        # Set when a routed line lands or a speech check ends, so the group
        # routing wait (_run_group_turn) wakes at once instead of on its
        # next poll. The poll stays as the fallback for everything else.
        # Made per wait, on the loop that waits on it.
        self._route_wake: Optional[asyncio.Event] = None
        # Participant transcripts that arrived and that a gate judged not to
        # be speech ({reason, text}): implausible_rate, no_speech, probe_pad,
        # low_transcriber_confidence, not_english.
        # A room turn whose only words are these is skipped rather than
        # answered (group_turn_skipped, pipeline 2026-09-24a; see
        # _run_group_turn). A low_confidence line is NOT one of them (24b):
        # it is a real short answer as often as not, and routes as before.
        # Taken with the unrouted texts, so it never outlives the turn that
        # reads it.
        self._unreliable_arrivals: List[dict] = []
        # The floor holder's reply a barge-in cut before any of it reached
        # the page, until the onset that cut it has a verdict
        # (_rerequest_unheard_cut, pipeline 2026-11-14a).
        self._unheard_cut: Optional[dict] = None
        # Participant lines being heard again right now (_speech_check): a
        # transcript that has arrived and is not written yet, which a room's
        # routing waits for as it waits for one still owed by the scribe.
        self._speech_checks_pending = 0
        # The text of the line being checked, while it is (see
        # _speculative_route): what a room asks the director on meanwhile.
        self._speech_checking_text: Optional[str] = None
        self._preroll = bytearray()
        # (ended_at, agent_id, text), last 6. The timestamp is what bounds the
        # echo guard to the window in which playback echo is physically
        # possible; see _is_echo and ECHO_WINDOW_SECONDS.
        self._recent_agent_texts: List[tuple] = []
        # agent_id -> (words, relayed ms) over that character's whole, uncut
        # turns: its measured speaking rate for heard_text (_heard_wpm).
        self._speech_rate: Dict[str, tuple] = {}
        self._last_group_speaker: Optional[str] = None
        # #297 routing keep: unnamed turns in a row the last speaker has kept
        # (reset in _finalize_member_inner whenever the speaker changes, the
        # one place every path that changes it passes), and whether the last
        # character line was cut or never heard whole (_keeps_last_speaker
        # does not count a "?" the participant never heard as one to answer).
        self._kept_streak = 0
        # The member a kept turn counted in _kept_streak before its line was
        # said; cleared by _run_group_turn once that turn's own reply is said,
        # and taken back by the next route if it never was (suppressed, grant
        # failed, dropped, cancelled), so the streak counts kept lines that
        # were said. Not by just any line of that member's (a probe's, a late
        # older reply), which is not the kept turn's reply.
        self._kept_owed: Optional[str] = None
        # Set when the kept member finalizes a said line after this turn's
        # grant; reset before each grant.
        self._kept_said: Optional[str] = None
        self._last_line_cut: Optional[dict] = None
        # Room members whose own history ends partway through their last
        # line, because the participant cut it off and the heard words were
        # kept, until they have said another line (pipeline 2026-11-28a;
        # _grant tells such a member not to finish the cut sentence).
        self._cut_members: set = set()
        self._turn_index = 0
        self._pending_direction: Optional[dict] = None
        # (agent_id, field, value) for every scenario voice this model cannot
        # speak, so _note_unusable_voice says it once and not once per switch.
        self._unusable_voices: set = set()
        # Latch for the once-per-encounter console line about an actor whose
        # stage directions are going out unacknowledged. See _deliver_brief.
        self._unacked_reported = False
        # Every in-flight group-turn task. A fast second participant turn can
        # spawn a new _run_group_turn while a prior one still holds self._floor,
        # so an interaction switch must cancel ALL of them, not just the most
        # recent, or the floor-holder is orphaned and dead-airs the next segment.
        self._group_turn_tasks = set()
        # The room's post-turn steering reviews, off the floor (issue #25; see
        # _spawn_room_steer). Tracked so teardown can cancel them, and say so
        # (_cancel_room_steers); an interaction change leaves them to finish.
        # The lock keeps two reviews from overlapping, so they run one at a
        # time in turn order; _room_steer_running is the one holding it.
        self._room_steer_tasks: set = set()
        self._room_steer_lock = asyncio.Lock()
        self._room_steer_running: Optional[asyncio.Task] = None
        # Planted triggers fire in order within the current interaction. They
        # are the measurement: each maps to ESCI items, and the participant's
        # response to it is what a rater scores.
        self._trigger_idx = 0
        # Consecutive filler-only participant turns the next planted beat has
        # been held over in a cascade room (#297, ROOM_BEAT_FILLER_DEFER).
        self._filler_defer_n = 0
        # The keep-going fallback's own counter (see _keep_going_trigger): it
        # never touches _trigger_idx or _fired, which are the measurement.
        self._after_idx = 0
        self._fired: List[str] = []
        self._last_activity = time.time()
        self._turns_this_interaction = 0
        self._handoff_briefed = False
        # See _brief_handoff / _take_direction (pipeline 2026-11-28a).
        self._handoff_reply_in_flight = False
        # The closing-line note was put back once already (_handoff_line_owed).
        self._handoff_rearmed = False
        # An end_conversation call made in place of the closing line was held
        # once already (_on_tool_call).
        self._handoff_end_held = False
        self._handoff_probed = False
        self._interaction_started_at = time.time()
        # The encounter clock (storage.encounter_timing): floor, wrap, hard
        # stop, measured from here — the socket opening, which is when the
        # page's timer starts.
        self._encounter_started_at = time.time()
        self._floor_held_noted = False
        self._wrap_noted = False
        self._ceiling_noted = False
        # The end policy of 2026-09-28 (issue #34; see _hold_to_ceiling): the
        # reasons an automatic end was already held for (auto_end_held is
        # written once per reason), whether the participant has been told
        # they may move on (move_on_open, at the floor), when a held
        # end_conversation last asked for a reply, and the tasks waiting to
        # ask for one (_reply_after_held_call).
        self._auto_end_held_noted: set = set()
        self._move_on_noted = False
        self._held_call_reply_at = 0.0
        self._held_call_tasks: set = set()
        # A ROOM member's end_conversation call that was held (issue #181,
        # s_1794253712_581349): the task answering it, by member, and the
        # members whose call was held. See _held_end_left_floor_silent.
        self._end_call_tasks: dict = {}
        self._held_end_calls: set = set()
        # THE TURN CUE (issue #49; see _maybe_turn_open). Whether turn_open has
        # gone to the page since the last line started or the participant last
        # began to speak; every character turn the page was told of and has
        # not yet said it finished playing ({seq: {agent_id, audio, done,
        # at, end}}, `end` being where that line's own audio ends on the
        # playback clock), keyed by the turn number its playback acks name;
        # the turn the page is filling now; and whether a participant turn is
        # being closed (_on_turn_ended: briefed and committed, not yet
        # answered).
        self._cue_open = False
        self._cue_turns: dict = {}
        self._cue_seq: Optional[int] = None
        self._participant_turn_closing = False
        # THE PARTICIPANT OPENS (the researchers' rule of 2026-09-28, pipeline
        # 2026-09-28b; see _await_participant). True from the start of a
        # conversation until the participant's first ACCEPTED line (a
        # user_turn, not a line a gate suppressed): no character speaks before
        # it. Armed by run() and again at a move to somebody new (S1's
        # hand-off). `_first_line_at` is the encounter's first accepted line,
        # which the 7:00 floor counts from; `_conversation_opened_at` the
        # current conversation's, which the S1 timebox counts from.
        self._awaiting_participant = False
        self._awaiting_reason = "start"
        self._awaiting_since = 0.0
        self._first_line_at: Optional[float] = None
        self._conversation_opened_at: Optional[float] = None
        self._switching = False
        # True for the whole of _enter, i.e. while the sessions behind self.rt
        # are being torn down and rebuilt. _model_to_client must not pump
        # during that window: between _close_room and the replacement session's
        # connect(), self.rt points at a session whose websocket is already
        # gone, and rt.events() then raises RuntimeError("connect() first"),
        # which propagates out of run()'s wait and drops the participant
        # mid-encounter.
        self._transitioning = False
        # Re-entrancy guard for _advance_segment: three concurrent coroutines
        # can reach it at once, and without this a second advance that arrives
        # while one is in flight double-increments and skips a scored beat.
        self._advancing = False
        # A timeboxed interaction's closing line has been briefed / forced.
        self._handoff_briefed = False
        self._handoff_probed = False
        # Every finalize runs as a task — from the 1:1 pump, from a room
        # member's pump, and from either barge-in path. References are kept for
        # two reasons: so exceptions are retrieved (logged) instead of silently
        # swallowed, and so run()'s teardown can wait out a turn that is still
        # inside its transcript grace before the store is closed underneath it.
        self._finalize_tasks: List[asyncio.Task] = []
        # agent_id -> (transcript buffer, turn state) for every live room pump.
        # The 1:1 barge-in path reaches the in-flight turn through
        # self._agent_text and self._speaking; a room member's equivalents are
        # per-pump locals inside _pump_member, so they are published here for
        # the same reason. _client_to_model has to close the interrupted
        # member's turn, empty its buffer and release the floor from outside
        # the pump that owns them.
        self._member_turns: dict = {}
        # The line each character's in-flight retry is standing in for; see
        # _retry_reply and _note_retry_outcome.
        self._retry_lost: dict = {}
        # The participant's audio since the gateway last returned a
        # transcript, 1:1 only (see REPLAY_KEEP_S and _replay_speech). Cleared
        # by every user_transcript, at a character switch, and after a replay.
        self._replay_pcm = bytearray()
        self._replay_pending = False   # a replayed line not yet heard/answered
        # Set when the 1:1 pump has closed a socket ITSELF because the gateway
        # ignored a request and its retry: _reconnect_after_gateway_close then
        # rebuilds despite the close being ours, and replays the line.
        self._rebuild_for_replay = False
        self.room: Optional[GroupRoom] = None
        self._pumps: List[asyncio.Task] = []
        self._member_states: Dict[str, _MemberState] = {}
        self._speech_started_at = 0.0
        self._barged = False
        # 1:1: the reply the open turn's audio came from, and the reply the
        # participant last cut off, which gets no second turn (see the
        # agent_audio branch of _pump_events).
        self._turn_response_id: Optional[str] = None
        self._barged_response_id: Optional[str] = None
        # The bridge's cancelled_output summaries by reply id, the last few:
        # what an interrupted turn with no text of its own is filled from
        # (see _text_from_cancelled_output).
        self._cancelled_summaries: Dict[str, dict] = {}
        # Held replies are flushed to the client faster than real time, so the
        # server can finish a turn seconds before the participant has heard
        # it. This clock tracks when audio already sent will finish playing,
        # which is what "heard" has to mean for interruptions.
        self._play_cursor = 0.0
        # When the page's last play_end ack arrived: the page's own word that
        # a line has stopped playing, which the follow-up gap counts from
        # (_await_followup_gap). Later than the clock above by the page's
        # output latency, so a gap counted from it is silence actually heard.
        self._heard_end_at = 0.0
        self._last_played: Optional[dict] = None   # {agent_id, start, end, text}
        # [start, end] of the audio the page has been playing, contiguous
        # chunks merged, a barge-in's cut applied; the last few. What the
        # speech check asks "was a character playing?" of (_said_over_playback):
        # _last_played is a CHUNK on the 1:1 route, not a line.
        self._play_spans: List[list] = []
        # The few lines before _last_played, in the same shape: a room's reply
        # can be queued on the page behind a line that is still playing, and a
        # barge-in then cuts the one in front (see _note_played).
        self._played_lines: List[dict] = []
        # Rooms: when the participant's last turn was committed on the scribe,
        # and when the floor was last granted through _grant. A barge-in inside
        # ROOM_SPLIT_TURN_S of the first, on a reply granted after it, is the
        # participant resuming (see _split_turn_continues).
        self._participant_commit_at = 0.0
        # The 1:1 half of #322. The session the last participant turn was
        # committed to, while the reply to it is still in flight; whether any
        # audio of the turn now speaking has been sent to the page; and, after
        # an unheard reply was dropped, the session owed an answer and then
        # the commit that answers it (see _drop_unheard_reply).
        self._commit_reply_rt = None
        self._turn_audio_heard = False
        self._unheard_drop_rt = None
        self._unheard_drop_commit_at = None
        self._floor_granted_at = 0.0
        self._turns_without_transcript = 0
        self._scribe_pump: Optional[asyncio.Task] = None
        # (agent_id, line) for each finished line the room relayed to the
        # OTHER members as text (GroupRoom.tell). _strip_context_echo checks a
        # reply against these, so it has to be able to leave out the speaker's
        # own: a flat list of strings stripped a character's line to nothing
        # whenever the gateway answered one turn twice with the same words,
        # which is precisely the doubled reply second_reply_split exists to
        # record. The room never tells a member its own line (exclude=), so
        # neither does this check.
        self._recent_told: List[tuple] = []
        # Room memory hygiene (pipeline 2026-10-01a; see _memory_forget).
        # `_played_rids`: reply id -> when its audio first reached the page,
        # so a reply that was heard is never deleted as unplayed.
        # `_lines`: (agent id, reply id) -> a finalized line (text, what its
        # colleagues were told, what its character kept), for a cut that
        # lands after the turn was written. `_line_cuts`: a cut that landed
        # BEFORE it was, for the finalize to apply. `_memory_handled`: reply
        # id -> reason, so one reply gets one operation.
        self._played_rids: Dict[str, float] = {}
        self._lines: Dict[tuple, dict] = {}
        self._line_cuts: Dict[tuple, dict] = {}
        self._memory_handled: Dict[str, str] = {}
        # Room members the gateway closed (pipeline 2026-10-14a; see
        # _rebuild_member). `_room_heard`: the room's conversation as its
        # characters hold it, in order, which is what a rebuilt member is
        # seeded with: the participant's accepted lines, and each character's
        # lines as its own conversation kept them (`kept`) and as its
        # colleagues were told them (`told`), room memory's decisions
        # included. `_member_rebuilds`: agent id -> the rebuild in flight.
        # `_member_reconnects`: agent id -> connect attempts spent this
        # encounter (ROOM_RECONNECT_LIMIT). `_member_notes`: agent id -> the
        # one-reply scene note a rebuilt member opens under. `_lost_sessions`:
        # sessions already taken as lost, so the pump's end and the room's
        # _went_deaf are one loss and not two. `_dropped_unanswered`: floor
        # holders whose session went before any of their reply reached the
        # page -> that session, for the turn waiting on a grant to it to
        # grant again (only a grant to that very session; a grant decided
        # since went to whatever session the member had by then);
        # `_floor_reply_began` says whether the floor holder's reply has.
        # `_member_seated_at`: agent id -> when a rebuilt member was put back,
        # so a participant line it missed the audio of is told to it, unless
        # it is in what the member was given (`_member_seeded_seq`: the last
        # line of _room_heard it was given).
        self._room_heard: List[dict] = []
        self._member_rebuilds: Dict[str, asyncio.Task] = {}
        self._member_reconnects: Dict[str, int] = {}
        self._member_notes: Dict[str, str] = {}
        self._lost_sessions: List[object] = []
        self._dropped_unanswered: Dict[str, object] = {}
        # Floor holders whose reply was cut unheard because the participant
        # resumed their own turn (#322) -> that session, for the turn waiting
        # on the grant to give its beat back.
        self._resume_dropped: Dict[str, object] = {}
        self._floor_reply_began = False
        self._member_seated_at: Dict[str, float] = {}
        self._member_seeded_seq: Dict[str, int] = {}
        self._room_lost_said = False
        self._floor = asyncio.Lock()
        # Set when the room's scribe pump ends under a live encounter. The
        # scribe is the ONLY participant transcript channel in a room, so past
        # that point the runner must stop asserting what the participant said.
        self._scribe_lost = False
        # Serialises every session.update on the 1:1 wire. A brief is a
        # persistent session.update, not a per-response one, so two of them
        # racing does not merge — the later one simply replaces the earlier, and
        # the steering trail then records a stage direction that was withdrawn
        # before it could govern anything.
        self._brief_lock = asyncio.Lock()
        # A room member's reset to its plain brief after a directed line, per
        # member, while it is going out (_spawn_brief_reset; #216).
        self._brief_resets: Dict[str, asyncio.Task] = {}
        self._watch_store_for_swallowed_failures()

    # ── lifecycle ──────────────────────────────────────────────────────────
    def _instructions(self, director_note: str = "") -> str:
        # Reuse the engine's prompt builder so the voice agent and the text
        # agent are the same character, persona knobs, branches, and the
        # director's intent all compose exactly as they do in text mode.
        engine = self.session.engines[self.agent_id]
        # Pass the CURRENT interaction's mode, not the scenario-level mode: a
        # group scenario (e.g. S3) continues as 1:1 series segments, and those
        # segments must not receive the multi-party MEETING framing.
        base = engine._system_prompt(
            self.session.triggered_branches, director_note or None,
            group=self.is_group(),
        )
        # No VOICE block and no MEETING block are built here any more. They were
        # a second copy of rules engine.py was already emitting — a tighter
        # length cap than the mode line above it, a floor rule already in the
        # group branch — and the two copies disagreed. Both now live in
        # engine.SPEECH_RULES / engine.MEETING_RULES, which this call has
        # already placed at the end of `base`, so what the actor reads last
        # about how to speak is one rule and not three. See the comment on
        # SPEECH_RULES for what the duplication was measured to cost.
        #
        # The continuation note rides on EVERY brief while it stands, not just
        # the one issued at the interaction boundary. Attached only at the
        # boundary it never reached the actor: no one speaks there, and the
        # next thing to happen is the participant's turn, whose brief
        # (_brief_next_beat, _brief_member) and the closing re-brief from
        # _steer both rebuild the instructions from this method and so replaced
        # the note instead of composing with it. That is why S2's Morgan could
        # still open "the deflection ladder" with a fresh greeting. Appended
        # last so a DIRECTOR NOTE, which the briefs add after this, still has
        # the final word.
        opening = ""
        note = getattr(self, "_opening_note", "")
        if note and getattr(self, "_opening_agent", None) in (None, self.agent_id):
            opening = note
        room_rule = ""
        if self.is_group():
            # Every member's input carries the other characters' fanned-out
            # audio labelled "user" (see GroupRoom.hear). Measured live
            # (2026-09-14, S3C, Noor): a member granted the floor right after
            # another character's line answered THAT line as if it were an
            # unintelligible participant — the model's stock "I'm sorry, but I
            # don't think that's quite right based on what I'm hearing. Could
            # you clarify what you mean?", four times in one turn. Said once
            # here, for rooms only: what a member hears that is not the
            # participant is a colleague, and confusion is never voiced.
            #
            # The second paragraph is origin/main's (cabc1dd, df1ab83) and is
            # about the OTHER way a colleague reaches a member: as a
            # parenthesised context note from GroupRoom.tell, on the families
            # whose row says relay_colleagues_as_text. Both halves are needed
            # now, because after this merge a room uses BOTH channels — audio
            # on plain flash, text on native-audio and gpt — and a member must
            # handle a colleague correctly whichever way it arrives.
            # _strip_context_echo is the second line of defence for the route
            # that parrots the note anyway.
            room_rule = (
                "\n\nThe other people in this room are audible to you. A voice "
                "that is not the participant is one of them, not "
                "something you must answer. Never say that you did not understand "
                "or did not catch something, never ask anyone to clarify what they "
                "mean, and never apologise for mishearing: answer the last thing "
                "that was actually said to you, or stay quiet."
                "\n\nYou will sometimes receive notes in parentheses telling you "
                "what a colleague just said. They are context only. Never read "
                "them out and never narrate what a colleague said (no 'Casey just "
                "said...'): respond as someone who heard it, in your own words. "
                "If the participant addresses someone else by name, stay silent "
                "and let them answer. Do not repeat or rephrase what another "
                "person just said, and do not answer every turn: leave room for "
                "quieter colleagues."
            )
            room = getattr(self, "room", None) or getattr(self, "_opening_room", None)
            if getattr(room, "hearing", None) is not None:
                room_rule = ROOM_RULE_CASCADE
        # A room member rebuilt after the gateway closed its session opens
        # under a note of its own, as a rebuilt 1:1 session does under
        # _reconnect_note, and only that member (pipeline 2026-10-14a; see
        # _member_reconnect_note). Spent once it has spoken.
        member_note = ""
        if self.is_group():
            member_note = (getattr(self, "_member_notes", None) or {}).get(
                self.agent_id, "")
        return (base + _LANGUAGE_RULE + self._scene_note + member_note
                + opening + room_rule)

    # ── the framing line, on a family that cannot be steered after connect ──
    def _steering_is_inert(self, model: Optional[str] = None) -> bool:
        """True on a family whose row says a mid-session session.update is
        not honoured — the configured nto.gemini-live-2.5-flash. On such a
        family the ONLY brief the actor ever reads is the one sent at
        connect, so anything that has to reach it goes there or nowhere."""
        caps = _realtime.capabilities_for(model or realtime_model())
        return caps is not None and not caps.honours_session_update

    def _lead_opens_on_a_hello(self, agent) -> bool:
        """True when the room's first beat is the lead's and is a greeting
        that scores nothing (S3A/S3B `t0_hello`, `esci: []`): its cue says a
        hello-only first line gets only a hello back, so the FIRST REPLY note
        must not also tell the lead to make an opening move in that reply
        (#218). S4A/S4B open on a scored beat and keep the opening move."""
        triggers = self._triggers()
        if not triggers:
            return False
        first = triggers[0]
        return (self._trigger_agent(first) == getattr(agent, "id", None)
                and not first.get("esci"))

    def _first_room_reply_note(self, opening: str,
                               hello_only: bool = False) -> str:
        """A room lead's framing, as a standing note for its FIRST reply.

        Until pipeline 2026-09-28b this was the direction that made the lead
        open the scene unprompted (_open_group_scene). The participant opens
        every conversation now, so the room's `opening:` is what the lead's
        answer to their first line carries, as a 1:1 `opening:` always was
        (_first_reply_note). Three of the four group `opening:` values are
        third-person stage notes, so the note still names which part is to be
        spoken and forbids describing the scene aloud: a narrator voice-over
        would be the encounter's first character turn, and a rater scores it.
        A FIRST REPLY header like the 1:1 note's, not a DIRECTOR NOTE, so a
        beat briefed for the same reply (_brief_member) stays the only
        director note in the brief. No sentence count: SPEECH_RULES sets it.

        `hello_only` (_lead_opens_on_a_hello): the lead's first beat is a
        greeting that stops after the hello when that is all they said, so
        the note says the same instead of "make your opening move" (#218).
        """
        if hello_only:
            move = (
                "Begin with a greeting of one short sentence, the kind two people who work together actually exchange. Never introduce yourself or recap the situation to someone who already knows it. "
                "If all they have said is hello, that greeting is the whole of this reply: say hello back and stop. If they have already asked something, the greeting fronts your answer to it. "
            )
        else:
            move = (
                "Begin with a greeting of one short sentence, the kind two people who work together actually exchange: a hello and a how-are-you. Never introduce yourself or recap the situation to someone who already knows it; say only what they could not know, in plain words, if there is such a thing. Then, in the same reply, make your opening move. "
            )
        return (
            "\n\nFIRST REPLY, for you alone — never say any of this out loud:\n"
            "The participant speaks first. "
            + move +
            "Your FIRST "
            "reply in this meeting, whatever they opened with, is where the "
            f"scene is found: «{opening}». If that quotes a line of dialogue, "
            "say that line, in your own words if you like, as your answer to "
            "them; where it describes the situation instead, answer them from "
            "inside that situation, as yourself. Never read the description "
            "out, and never narrate or describe the scene or your own "
            "actions: speak only what your character says to the people in "
            "the room. That belongs to your first reply ONLY."
        )

    def _first_reply_note(self, opening: str, agent_name: str = "") -> str:
        """The 1:1 framing, as a standing note for the actor's FIRST reply.

        In a 1:1 the participant speaks first, so the interaction's `opening:`
        is not a line the character delivers unprompted — it is what their
        first reply carries, whatever the participant opened with. Live, with
        a lost participant ("Hello." / "Good morning." / "What? Hello."), an
        actor with no framing answered in content-free fragments ("The
        pack." / "The numbers.") because it had nothing to converse ABOUT;
        the scene existed on the situation card and nowhere in the room.
        """
        # Two shapes of `opening:` in the bank, and the note has to cover
        # both: S2's are lines the character says ("The pack went out this
        # morning..."); S1's are a quoted line plus a third-person stage note
        # ("Next morning you and Drew reach the coffee machine together,
        # speak, or not."). Live, an actor handed the S1 shape read the stage
        # note out loud as its first reply, so the note names which part is
        # to be spoken and forbids narrating the rest, exactly as the group
        # direction does.
        if self._opening_is_stage_note(opening, agent_name):
            # S1's second interactions ("Next morning you and Drew reach the
            # coffee machine together, speak, or not." / "You run into Sam by
            # the elevators...") describe the character in the THIRD PERSON
            # and quote nothing. Handed the general note below, the live
            # actor read the description out as its first line ("Drew: Next
            # morning you and Drew reach the coffee machine together, speak,
            # or not.") — measured 2026-09-14, S1B hesitant run, first Drew
            # turn. So a note that names the actor and quotes no dialogue is
            # never put in guillemets, never offered as something to say, and
            # the first reply is sent to the brief's own opening move instead.
            return (
                "\n\nFIRST REPLY, for you alone — never say any of this out loud:\n"
                "The other person speaks first. "
                "Begin with a greeting of one short sentence, the kind two people who work together actually exchange: a hello and a how-are-you. Never introduce yourself or recap the situation to someone who already knows it; say only what they could not know, in plain words, if there is such a thing. Then, in the same reply, make your opening move. "
                "Whatever they open with — a "
                "greeting, a false start, half a sentence, or not much at all — "
                "your FIRST reply is your own opening move, the one your brief "
                "describes under how you behave, said in the first person as "
                "yourself. Where the scene is found, for you only and not to be "
                f"spoken: {opening} That is a stage note about you, written in "
                "the third person; it is not a line, so never read it out, never "
                "narrate it, never describe the scene or your own actions — "
                "speak only what your character says to the person in front of "
                "you, then hand the floor back to them. That belongs to your "
                "first reply ONLY. Their very first utterance is the only first "
                "one: when they greet you again, say \"what?\", \"hello?\" or "
                "\"what about it?\", that is NOT a new start — the scene is "
                "already open and you have already made your opening move, so "
                "never make it again in any form, not those words and not a "
                "paraphrase. From your second reply on: answer the thing they "
                "actually said, in one plain sentence, and if they gave you "
                "nothing to answer, ask them one question about it — a "
                "different question each time."
            )
        return (
            "\n\nFIRST REPLY, for you alone — never say any of this out loud:\n"
            "The other person speaks first. "
            "Begin with a greeting of one short sentence, the kind two people who work together actually exchange: a hello and a how-are-you. Never introduce yourself or recap the situation to someone who already knows it; say only what they could not know, in plain words, if there is such a thing. Then, in the same reply, make your opening move. "
            "Whatever they open with — a "
            "greeting, a false start, half a sentence, or not much at all — "
            f"your FIRST reply is where this scene is found: «{opening}». If "
            "that quotes a line of dialogue, say that line, in your own words "
            "if you like; where it describes the situation instead, begin "
            "from that situation as yourself — never read the description "
            "out, and never narrate or describe the scene or your own "
            "actions: speak only what your character says to the person in "
            "front of you. Then hand the floor back to them. That belongs to "
            "your first reply ONLY. Their very first utterance is the only "
            "first one: when they greet you again, say \"what?\", \"hello?\" "
            "or \"what about it?\", that is NOT a new start — the scene is "
            "already open and you have already said where you stand, so never "
            "say it again in any form, not those words and not a paraphrase. "
            "From your second reply on: answer the thing they actually said, "
            "in one plain sentence, and if they gave you nothing to answer, "
            "ask them one question about what they came in to say — a "
            "different question each time."
        )

    @staticmethod
    def _opening_is_stage_note(opening: str, agent_name: str = "") -> bool:
        """True for an `opening:` that is a description OF the actor rather
        than a line BY the actor: it names the character in the third person
        and quotes no dialogue. Mel's "Saw Drew's message last night..." names
        Drew, not Mel, and is her line; "Next morning you and Drew reach the
        coffee machine together" names Drew and is a stage note."""
        if not agent_name:
            return False
        if re.search(r'["“”«»]', opening):
            return False
        return re.search(r"\b" + re.escape(agent_name) + r"\b", opening) is not None

    def _fold_opening(self, agent, *, group: bool) -> Optional[bool]:
        """Put the current interaction's `opening:` where this family will
        actually read it, and write down which way it went.

        Returns True when the framing was folded into the connect-time brief
        (the actor's session must be built AFTER this call), False when the
        family honours mid-session updates and the existing path carries it
        (the t1 beat's cue in 1:1), None when the interaction has no
        `opening:` at all. A room's lead is folded on every family since
        pipeline 2026-09-28b: nothing prompts it to open the scene any more,
        so the framing rides on each brief it is given until it has spoken
        under it (_first_room_reply_note), and the room's first unnamed turn
        goes to it (_run_group_turn).

        Recorded as `opening_framing` either way, because the two routes are
        not equally trustworthy and an analyst reading the record has to be
        able to tell which one this encounter's first line came through.
        """
        opening = str(self._interaction().get("opening") or "").strip()
        if not opening:
            return None
        model = realtime_model()
        folded = group or self._steering_is_inert(model)
        if folded:
            self._opening_note = (self._first_room_reply_note(
                                      opening, self._lead_opens_on_a_hello(agent))
                                  if group else self._first_reply_note(
                                      opening, getattr(agent, "name", "") or ""))
            self._opening_agent = agent.id
        else:
            self._opening_note = ""
            self._opening_agent = None
        self.session.store.event(
            "opening_framing", agent_id=agent.id, interaction=self._interaction_id(),
            segment=self.segment, mode="group" if group else "one_to_one",
            via=("first_reply_note" if group else
                 "connect_brief" if folded else "trigger_cue"),
            model=model, honours_session_update=not self._steering_is_inert(model),
        )
        return folded

    def _end_of_turn_confirm_ms(self) -> int:
        """How much MORE quiet than its own bar the runner must hear before a
        1:1 turn end is real on the sockets it is feeding now.

        The family's measured gateway window (REALTIME_FAMILIES, the gemini
        row: 1500 ms) less the runner's own VAD_SILENCE_MS (900). Zero on a
        family that asks for no window (gpt: server VAD off, the runner's bar
        is the only turn close, unchanged). Read off the room where there is
        one, or the live 1:1 session, and only then off the process default —
        a room can be opened on a model the process is not on.
        """
        model = None
        room = getattr(self, "room", None)
        if room is not None:
            model = getattr(room, "model", None)
        elif getattr(self, "rt", None) is not None:
            model = getattr(self.rt, "model", None)
        floor = _realtime.end_of_turn_silence_ms_for(model or realtime_model())
        return max(0, int(floor or 0) - int(self.vad.silence_ms))

    def _new_session(self, *, instructions: str, voice: str) -> RealtimeVoiceSession:
        """One 1:1 session, with the family's measured end-of-turn window on
        it (see REALTIME_FAMILIES and RealtimeVoiceSession.turn_detection)."""
        rt = RealtimeVoiceSession(
            instructions=instructions, voice=voice, tools=[END_SEGMENT_TOOL],
        )
        rt.session_id = getattr(self.session, "id", None)
        # The scenario's switches, if it has them. Held here, not on the
        # session, so a reconnect does not turn them off again.
        rt.switches = None
        if (getattr(self.session.scenario, "switch_check", None)
                and rt.capabilities.family == "cascade"):
            if getattr(self, "_switches", None) is None:
                self._switches = switch_check.Switches()
                self.session.store.event("switch_check", rule=switch_check.RULE,
                                         model=switch_check.CHECK_MODEL)
            rt.switches = self._switches
        # From the first frame, not only once its pump starts (see
        # _pump_events): the transcript gate counts voiced audio per commit.
        rt.voiced_bar = self.vad.effective_threshold
        # And each commit is dated by the VAD's speech start (issue #50).
        rt.speech_began = lambda: self._speech_started_at
        # And starts the speech check as each commit goes out (pipeline
        # 2026-09-30a; _on_participant_commit).
        rt.on_commit = self._on_participant_commit
        bind_reply_trace(self, rt)
        window = _realtime.end_of_turn_for(getattr(rt, "model", realtime_model()))
        if window is not None:
            rt.turn_detection = window
        return rt

    def is_group(self) -> bool:
        """Group only while the *current* interaction puts several characters in
        the room, S3 opens as a group meeting and continues as one-on-ones."""
        if self.interactions:
            return self._interaction_mode() == "group"
        return self._scenario_is_group

    def _resolve_agents(self) -> List:
        """Characters active in the current interaction, in order. Falls back to
        the whole cast for legacy scenarios that have no interaction list."""
        by_id = {a.id: a for a in self.cast}
        interaction = self._interaction()
        spec = interaction.get("agents") or interaction.get("agent")
        if isinstance(spec, str):
            spec = [spec]
        if not spec:
            return self.cast or []
        resolved = [by_id[a] for a in spec if a in by_id]
        return resolved or self.cast

    def _interaction_mode(self) -> str:
        return self._interaction().get("mode", "group" if len(self.cast) > 1 else "one_to_one")

    def _interaction(self) -> dict:
        if self.segment < len(self.interactions):
            return self.interactions[self.segment]
        return {}

    def _continues_scene(self, interaction: dict) -> bool:
        """True when `interaction` carries on the scene already in progress.

        An interaction that opens a NEW scene says so by carrying an
        ``opening:`` — S1A's hallway run-in with Sam, who was not present for
        the conversation with Riley and should not remember it. An interaction
        with no ``opening:`` is the same conversation moving to its next beat:
        S2's "making the case" then "the deflection ladder" with the same
        Morgan, S3/S4's working session then its close with the same cast. An
        explicit ``continues:`` overrides the inference either way, for a
        scenario that would rather be told than inferred from.
        """
        explicit = interaction.get("continues")
        if explicit is not None:
            return bool(explicit)
        return not str(interaction.get("opening") or "").strip()

    def _continuation_note(self) -> str:
        """Scene note for an actor whose live session is being carried over.

        Only the label goes in: `observe` is the rater's yardstick, not
        something the character may be told."""
        note = (
            "\n\nSCENE: This is the same conversation, still in progress. Do "
            "not greet again, do not restart, and do not recap: carry on from "
            "what has already been said."
        )
        label = str(self._interaction().get("label") or "").strip()
        if label:
            note += f" It has now reached: {label}."
        return note

    def _triggers(self) -> List[dict]:
        return self._interaction().get("triggers", []) or []

    def _trigger_agent(self, trigger: dict) -> Optional[str]:
        """The character a planted beat is written for, if it names one.

        Prefer an explicit 'agent' field (id or name); otherwise infer from a
        cue that opens by naming a character, e.g. "Casey: 'Am I supposed...'".
        Returns an agent id, or None when the beat is not bound to anyone.
        """
        explicit = trigger.get("agent")
        if explicit:
            for a in self._resolve_agents():
                if explicit in (a.id, a.name):
                    return a.id
            return explicit
        head = _norm_speech(trigger.get("cue") or "").split()
        if not head:
            return None
        for a in self._resolve_agents():
            name_tokens = _norm_speech(a.name).split()
            if name_tokens and head[:len(name_tokens)] == name_tokens:
                return a.id
        return None

    def _next_trigger(self) -> Optional[dict]:
        triggers = self._triggers()
        if self._trigger_idx < len(triggers):
            trig = triggers[self._trigger_idx]
            # In a series the triggers belong to specific members (Jordan's
            # beat, then Casey's). Hold a beat written for a later member until
            # the series reaches them, so Jordan does not perform Casey's line
            # in Casey's absence and spend her trigger before her segment.
            if self._interaction_mode() == "one_to_one_series":
                bound = self._trigger_agent(trig)
                if bound and bound != self.agent_id:
                    return None
            return trig
        return None

    # How many times an interaction's `after_beats` list is gone through before
    # the fallback stops: a silent participant is prompted, not nagged to the
    # ceiling.
    KEEP_GOING_CYCLES = 2

    def _keep_going_trigger(self) -> Optional[dict]:
        """THE KEEP-GOING FALLBACK. A silent participant is only ever probed by
        a planted beat that has not fired yet, so once every beat is spent
        nothing prompts anyone again and the encounter sits in dead air until
        the ceiling: nothing ends an encounter before it unless the participant
        moves on (the end policy of 2026-09-28), and a character that tries to
        wrap up is held to it. s_1792620472_d091ed (S3A, 2026-10-21) fired all
        seven beats by 2:12, Casey said she should get back to her desk, Alex's
        end_conversation was held to the ceiling, and the next three minutes had
        no spoken line.

        An interaction can list `after_beats`: [{agent, on_silence}, ...], the
        moves its characters make once the planted beats are spent. They are
        used ONLY to prompt a silent participant (never on a participant's turn),
        cycle through the list KEEP_GOING_CYCLES times, and are not planted
        beats: they write keep_going_probe, not trigger_fired, spend no
        _trigger_idx and carry no ESCI items, so coverage is never overstated.
        None when the interaction lists none or a planted beat is still to come."""
        beats = self._interaction().get("after_beats") or []
        if not beats or self._next_trigger() is not None:
            return None
        if self._after_idx >= self.KEEP_GOING_CYCLES * len(beats):
            return None
        b = beats[self._after_idx % len(beats)]
        line = b.get("on_silence")
        if not line:
            return None
        return {"id": f"keep_going_{self._after_idx + 1}", "agent": b.get("agent"),
                "cue": line, "on_silence": line, "esci": [], "keep_going": True}

    def _next_probe_trigger(self) -> Optional[dict]:
        """What to say to a silent participant: the next planted beat, else the
        interaction's keep-going move."""
        return self._next_trigger() or self._keep_going_trigger()

    def _director_note(self, direction: str) -> str:
        """Wrap a stage direction the one way every path in this file wraps it.

        Five call sites used to carry their own copy of the same f-string, so
        the wording could only ever be improved in four of them.

        What the wording has to do: be read, not spoken. The old
        "(follow precisely, never mention)" put the actor in the posture of
        executing a script it must conceal, which is a different mental posture
        from being a person with a grievance — and it read as production
        vocabulary handed to someone standing by an elevator. "Never say it out
        loud" is the part that was load-bearing; keep that and drop the cloak.

        The "DIRECTOR NOTE" marker itself stays: it is the token the runner's
        own tests look for to prove a beat was briefed, and the steering log a
        rater reads is keyed to the text that follows it.
        """
        return f"\n\nDIRECTOR NOTE, for you alone — never say any of this out loud:\n{direction}"

    def _trigger_instruction(self, trigger: dict, *, probing: bool) -> str:
        """Turn a planted trigger into a stage direction for the actor. The cue
        is what should happen next; on_silence is the probe that keeps a silent
        participant from turning into missing data.

        Written in the SECOND person, and it names the actor. The old wording —
        "Bring about this beat now" over a cue like "Sam defends: 'I did most of
        the legwork anyway'" — handed Sam a note about Sam in the third person,
        twenty lines under a brief that forbids both referring to himself in the
        third person and reading stage directions aloud. The beat still fired in
        most samples, but the actor was resolving that contradiction on the one
        turn the whole encounter is scored on. "beat" and "director note" are
        craft vocabulary besides, handed to someone standing by a lift.

        The wrapper has to read correctly around a cue written either way —
        "Sam defends: '...'" or "Defend yourself before you have thought about
        it" — because the cues live in the scenario bank and are not this file's
        to rewrite. "Your next move, as <name>" frames both as this character's
        own action without touching a word of the cue itself, which must reach
        the actor verbatim: it IS the measurement.

        "the participant" is gone from the probe for the same reason it is going
        everywhere else in the brief: it is the clinical noun for a research
        subject, and it was sitting in the sentence that asks the actor to be a
        person who has noticed the other one has stopped talking.

        The PROBE now uses that SAME framing, and that is the whole of the fix
        below. It used to say "say this now", which assumed `on_silence` was
        always a quoted line. It was, once. S1 and S2 still write theirs as
        speakable lines in the character's own register — deliberately, and
        pinned, so that every participant who freezes at a beat meets the same
        sentence and what differs between them is their answer and not the
        prompt. The naturalness round then rewrote S3's and S4's probes into
        DESCRIBED MOVES — "Read the silence as agreement and say that is the
        running order then", "They have not answered ... take it as the answer,
        dryly" — and "say this now: <description of a move>" is an instruction
        to speak the description.

        Measured on the gateway against the bank as it stood then, one synthetic
        silent participant throughout, 136 described-move turns per family:
        nto.gemini-live-2.5-flash leaked nothing (it re-reads the note as a move
        unprompted); gpt-realtime-2.1 spoke the note back at the person in the
        room on 10 of 136, three of them unarguable — "They haven't answered."
        opening a turn in the third person about the participant standing there
        (S3B t1), "You've said nothing, so I'm not filling the silence" (S3A
        t2), "the silence makes it worse" (S3A t3). Latent on the configured
        model, live on the family the study moves to if it wants mid-session
        steering that works.

        The obvious repair — tell the actor to branch, "if that is a line say
        it, if it describes a move make it" — was tried FIRST and is the wrong
        answer, which is worth recording because it looks right. Three branching
        wordings all closed the leak (0/24 on both families) and all bought it
        by making the actor deliberate about the note instead of acting on it:
        recall of the pinned S1/S2 wording fell from 0.86/0.90 (gemini/gpt) to
        0.44/0.66, and 8 of 36 quoted-line probes were abandoned mid-turn for a
        generic re-opening of the scene — a probe that fires precisely because
        there is no other signal, producing no signal. Asking an actor to
        classify its own direction costs more than the classification is worth.

        "Your next move, as <name>, now, in your own words" is what the probe
        says instead, because it never names a mode of delivery to get wrong: a
        line is a thing this character says next, a described move is a thing
        this character does next, and both are its next move. It needs no branch
        and asks the actor to decide nothing. It is also the formula the
        naturalness round drove 3,051 actor turns through on the cue path for
        zero spoken stage directions, so the probe is no longer the one path in
        this file still guessing at which style the bank was written in.

        PARALLEL-FORM EQUIVALENCE is what decided it, measured rather than
        argued: 272 probe turns per wording over every on_silence in the bank,
        both families, both forms of every pair driven with identical
        participant input. Under "say this now", S1A's probes were delivered
        less faithfully than its twin S1B's by 0.115 of pinned-wording recall,
        95% CI [-0.197, -0.033] — a gap excluding zero, between two forms that
        are supposed to be interchangeable, in a quantity nobody reading the
        ESCI scores afterwards could recover. Under this wording the gap is
        +0.045, CI [-0.156, +0.292], spanning zero. S2A/S2B spans zero under
        both.

        The cost, stated because it is real and one-sided: on
        nto.gemini-live-2.5-flash, recall of S1/S2's pinned lines falls 0.926
        [0.874, 0.971] -> 0.807 [0.724, 0.882], while on gpt-realtime-2.1 it
        rises 0.962 -> 0.981. Some standardisation of the probe's wording is
        being traded on the configured model for a form asymmetry that is a
        confound rather than noise. That is the right way round: S1A's own
        header already permits paraphrase and pins substance, not words, and a
        difference between forms is the one kind of variance the design cannot
        absorb.

        What is NOT claimed: that this alone closed the leak on the current
        bank. S3's owner fixed it from the other side in the same round, by
        rewriting S3's probes as "that ..." complements that cannot be spoken as
        they stand, and against today's bank neither wording leaks unarguably.
        S4's probes are still plain imperative described moves ("Take the
        silence for agreement and say you will send it round tonight"), so they
        are covered by this wrapper and not by that convention — and the content
        fix holds only while the wrapper keeps saying "say this now", which is
        the coupling that produced the bug. Both fixes standing is the point.
        One borderline case survives on both wordings, S4A t4 on gpt (1-2 of
        32), where the move performed in character and the words describing it
        coincide: "Silence is agreement. I'll send the schedule around tonight."
        Its twin S4B t4 produces 0 of 32, so that residue is a content-side
        asymmetry and belongs to S4A.

        The two clauses that are NOT the cue's are load-bearing and stay. "They
        have gone quiet" is why this beat is firing at all, and "then stop and
        let them answer" is the floor returning: a probe carries that beat's own
        move and never the next beat's work.
        """
        name = getattr(self.agent, "name", "") or "you"
        if probing and trigger.get("on_silence"):
            return (
                f"They have gone quiet. Your next move, as {name}, now, in "
                f"your own words, then stop and let them answer: "
                f"{trigger['on_silence']}"
            )
        return f"Your next move, as {name}, now, in your own words: {trigger['cue']}"

    def _fire_trigger(self, trigger: dict, *, probing: bool) -> str:
        if trigger.get("keep_going"):
            # Not a planted beat: nothing here is coverage (see
            # _keep_going_trigger).
            self.session.store.event(
                "keep_going_probe", trigger_id=trigger["id"],
                interaction=self._interaction().get("id"),
                segment=self.segment, agent_id=trigger.get("agent"),
                index=self._after_idx)
            self._after_idx += 1
            return self._trigger_instruction(trigger, probing=True)
        # A beat that fires, probe included, starts the next one's filler
        # count from nothing (#297).
        self._filler_defer_n = 0
        self._fired.append(trigger["id"])
        fields = dict(
            trigger_id=trigger["id"],
            interaction=self._interaction().get("id"),
            segment=self.segment,
            esci=trigger.get("esci", []),
            probing=probing,
            index=self._trigger_idx,
        )
        hearing = getattr(getattr(self, "room", None), "hearing", None)
        turn = hearing.active_turn if hearing is not None else None
        if turn is not None and not turn.granted and not probing:
            # The relay checkpoint may still turn this into clarification.
            turn.trigger_fired = fields
        else:
            self.session.store.event("trigger_fired", **fields)
        self._trigger_idx += 1
        return self._trigger_instruction(trigger, probing=probing)

    def _interaction_id(self) -> str:
        return self._interaction().get("id", f"i{self.segment + 1}")

    def _voice(self) -> str:
        """Each character keeps one voice for the whole encounter, so a
        participant hears the same person across interactions."""
        return self._voice_of(self.agent)

    def _voice_of(self, agent) -> str:
        """The realtime voice for one character.

        `realtime_voice` is the realtime path's own field and is asked for
        first. `voice_id` is the v1 cascade's field and is still worth asking:
        the v3 loader writes Gemini voice names into it (scenarios_v3._VOICES),
        so honouring it keeps every v3 scenario sounding as its author cast it.
        But it is ALSO where the group scenarios keep their ElevenLabs ids, and
        one of those silently costs the session its persona (see the roster
        comment at the top of this module). So neither field is trusted for
        being the right field: a value is used when the running model offers
        that voice, and otherwise the character falls back to its position in
        the roster, exactly as an uncast character always has.

        The fallback is not silent. A scenario that named a voice this model
        cannot speak is a casting decision that did not survive the run, and a
        rater listening for two distinguishable characters should be able to
        find out why they sound alike.
        """
        pool = realtime_voices()
        if not pool:
            # A model the capability table does not cover. Naming no voice is
            # the only safe answer: connect() refuses this model by name a
            # moment later, and until it does, an invented voice is the one
            # thing that could turn a loud refusal into a silent session.
            return ""
        for field in ("realtime_voice", "voice_id"):
            named = getattr(agent, field, None)
            if not named:
                continue
            if named in pool:
                return named
            self._note_unusable_voice(agent, field, named)
        idx = next((i for i, a in enumerate(self.cast) if a.id == agent.id), 0)
        return pool[idx % len(pool)]

    def _note_unusable_voice(self, agent, field: str, named: str) -> None:
        """Record once that a scenario's voice cannot be used on this model.

        Once, because _voice_of is called on every character switch and on
        every member of a room, and a line per call would bury the fact it is
        reporting. The value itself is written: an analyst reading this needs
        to see that it is an ElevenLabs id rather than a misspelt Gemini name,
        because those are different repairs to the scenario file.
        """
        key = (agent.id, field, named)
        if key in self._unusable_voices:
            return
        self._unusable_voices.add(key)
        self.session.store.event(
            "realtime_voice_unusable",
            agent_id=agent.id,
            field=field,
            value=named,
            model=realtime_model(),
            offered=realtime_voices(),
        )

    async def _advance_segment(self) -> bool:
        """Move to the next beat. Within a one_to_one_series that means the next
        character in the same interaction; otherwise the next interaction.
        Returns False when the encounter is over."""
        # This is reachable from three concurrent coroutines (a tool_call in a
        # pump, the participant's advance command, and _maybe_advance). The
        # check-and-set below has no await between test and set, so it is an
        # atomic non-blocking mutex: a second advance that arrives while one is
        # in flight becomes a no-op (return True, i.e. "handled") rather than a
        # second increment that would skip a scored interaction and orphan a
        # freshly connected session.
        if self._advancing:
            return True
        self._advancing = True
        # The advance is bookkeeping about which interaction the record is in,
        # and _enter is what makes that true on the wire. If _enter cannot make
        # it true — the gateway refused the replacement session — the
        # bookkeeping has to go back, or every event written afterwards is
        # stamped with an interaction that never opened while the previous
        # character carries on speaking. _enter has already told the
        # participant and the log; here we simply undo the advance and stay put,
        # so the next turn tries again rather than the encounter continuing
        # under a false heading.
        # The hand-off flags go back too (P6 review): restored to "not
        # briefed" past an expired timebox, the proactive hand-off would brief
        # and probe a second closing line three seconds later, and again after
        # every refused _enter. Restored as they were, the next turn's
        # _maybe_advance simply retries the advance.
        before = (self.segment, self._series_idx, self._trigger_idx,
                  self._turns_this_interaction, self._interaction_started_at,
                  self._handoff_briefed, self._handoff_probed,
                  self._filler_defer_n)
        try:
            agents = self._resolve_agents()

            # Still characters left in this series (e.g. Jordan then Casey).
            if self._interaction_mode() == "one_to_one_series" and self._series_idx + 1 < len(agents):
                self._series_idx += 1
                self._turns_this_interaction = 0
                self._handoff_briefed = False
                self._handoff_probed = False
                self._interaction_started_at = time.time()
                if not await self._enter(agents[self._series_idx],
                                         new_interaction=False):
                    (self.segment, self._series_idx, self._trigger_idx,
                     self._turns_this_interaction,
                     self._interaction_started_at, self._handoff_briefed,
                     self._handoff_probed, self._filler_defer_n) = before
                return True

            if self.segment + 1 >= len(self.interactions):
                return False

            self.segment += 1
            self._series_idx = 0
            self._trigger_idx = 0
            self._after_idx = 0
            self._filler_defer_n = 0
            self._turns_this_interaction = 0
            self._handoff_briefed = False
            self._handoff_probed = False
            self._interaction_started_at = time.time()
            if not await self._enter(self._resolve_agents()[0],
                                     new_interaction=True):
                (self.segment, self._series_idx, self._trigger_idx,
                 self._turns_this_interaction,
                 self._interaction_started_at, self._handoff_briefed,
                 self._handoff_probed, self._filler_defer_n) = before
            return True
        finally:
            self._advancing = False

    def _next_beat_hint(self) -> Optional[dict]:
        """Who comes next, so the UI can offer a way to move on.

        None for a timeboxed interaction: the clock moves it on, and the
        participant is not offered a choice about whether to meet the next
        character."""
        if self._timebox_seconds() is not None:
            return None
        agents = self._resolve_agents()
        if self._interaction_mode() == "one_to_one_series" and self._series_idx + 1 < len(agents):
            nxt = agents[self._series_idx + 1]
            return {"agent_id": nxt.id, "agent_name": nxt.name,
                    "label": self._interaction().get("label", "")}
        if self.segment + 1 < len(self.interactions):
            nxt_i = self.interactions[self.segment + 1]
            if self._continues_scene(nxt_i):
                # The same conversation moving to its next beat (S2's
                # deflection ladder with the same Morgan, S4's close with the
                # same three): nothing to "move on" to from where the
                # participant sits. The pacing advances it; they only see End.
                return None
            spec = nxt_i.get("agents") or nxt_i.get("agent")
            spec = [spec] if isinstance(spec, str) else (spec or [])
            by_id = {a.id: a for a in self.cast}
            names = [by_id[a].name for a in spec if a in by_id]
            return {"agent_id": spec[0] if spec else None,
                    "agent_name": " and ".join(names),
                    "label": nxt_i.get("label", "")}
        return None

    def _timebox_seconds(self) -> Optional[float]:
        """A fixed length for this interaction, from the spec's `timebox_seconds`.

        S1's opening conversation with the instigating colleague runs two
        minutes and then hands over to the counterpart whether or not the
        participant has finished with them: every participant meets Sam, and
        meets him with most of the encounter still to run. None for an
        interaction the turn-and-time gate paces (the study default).
        """
        raw = self._interaction().get("timebox_seconds")
        try:
            v = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
        return v if v and v > 0 else None

    async def _brief_handoff(self, elapsed: float) -> None:
        """Ask the current character to close the conversation on its next turn.

        The smooth version of a timebox. Cutting straight to the next scene
        left Riley mid-argument and Sam appearing under a banner, which read as
        the page breaking rather than the day moving on. Instead the actor gets
        a director note that its next line is its last, with the scenario's
        own `handoff` text (Sam is by the elevators; Drew is at the coffee
        machine), and the runner advances once that line has been spoken. The
        note is recorded as a stage direction like any planted beat, so the
        transcript pairs the closing line with what produced it.
        """
        async with self._brief_lock:
            if self._handoff_briefed:
                return
            nxt = (self.interactions[self.segment + 1]
                   if self.segment + 1 < len(self.interactions) else {})
            spec = nxt.get("agents") or nxt.get("agent")
            spec = [spec] if isinstance(spec, str) else (spec or [])
            by_id = {a.id: a for a in self.cast}
            names = ", ".join(by_id[a].name for a in spec if a in by_id)
            close = str(self._interaction().get("handoff") or "").strip()
            if not close:
                close = "You have to get going, so bring this to a natural close"
                close += f" and mention that {names} is around right now." if names else "."
            direction = (
                "This is your last turn in this conversation. " + close +
                " One or two sentences, in your own words, picking up from "
                "whatever they just said. Do not open a new question and do "
                "not wait for an answer."
            )
            instructions = self._instructions() + self._director_note(direction)
            try:
                acked = await self._deliver_brief(self.rt, instructions)
            except Exception as exc:  # noqa: BLE001 - retried at the next turn
                self.session.store.event(
                    "handoff_brief_failed", interaction=self._interaction_id(),
                    segment=self.segment, agent_id=self.agent_id,
                    message=redact_key(str(exc)),
                )
                return
            self._handoff_briefed = True
            self._pending_direction = {
                "acked": acked,
                "turn": self._turn_index,
                "segment": self.segment,
                "interaction": self._interaction_id(),
                "agent_id": self.agent_id,
                "agent_name": self.agent.name,
                "voice": getattr(self.rt, "voice", None),
                "stage_direction": direction,
                "trigger_id": None,
                "esci": [],
                "probing": False,
                "source": "handoff",
                "instructions_sha256": hashlib.sha256(instructions.encode()).hexdigest()[:16],
                "director_model": (self.director.model if getattr(self, "director", None)
                                   else provenance()["text_model"]),
            }
            self.session.store.event("stage_direction", **self._pending_direction)
            # A reply already asked for was asked for WITHOUT this note: the
            # participant spoke again while the previous turn's steering review
            # ran, and the review's _maybe_advance is what briefs here. That
            # reply must not take the note at its end (_take_direction), or
            # the closing line is recorded as said and never is (pipeline
            # 2026-11-28a; S1A sim 2026-11-28, s_1795890618_59f050: asked for
            # at 69.9 s, briefed at 70.9 s, and Riley was replaced by Sam with
            # no goodbye; 5 of 15 judged S1A reports).
            self._handoff_reply_in_flight = bool(
                getattr(self.rt, "responding", False) or self._speaking)
            self._handoff_rearmed = False
            self._handoff_end_held = False
            self.session.store.event(
                "handoff_briefed", interaction=self._interaction_id(),
                segment=self.segment, agent_id=self.agent_id,
                seconds=round(elapsed, 1), next=names or None,
            )

    async def _announce_opening(self) -> None:
        """The first interaction needs the same scene banner as later ones."""
        if not self.interactions:
            return
        present = self._resolve_agents()
        if self._interaction_mode() == "one_to_one_series":
            present = [self.agent]
        payload = {
            "index": 0,
            "interaction": self._interaction_id(),
            "label": self._interaction().get("label", ""),
            "mode": self._interaction_mode(),
            "agent_id": self.agent_id,
            "agent_name": self.agent.name,
            "new_interaction": True,
            "present": [{"id": a.id, "name": a.name, "role": a.role} for a in present],
            "next": self._next_beat_hint(),
        }
        self.session.store.event("segment_start", **payload)
        await self._send({"type": "segment_start", **payload})

    async def _open_room(self) -> None:
        """Group interaction: one session per character, all listening.

        The room is built into a local and published to self.room only once
        every session in it is connected. Publishing first and opening second
        was a silent way to lose a whole encounter: GroupRoom.open() tears down
        the sessions that did connect and re-raises, and its close() clears
        `sessions` and `scribe`, so a refused connect left self.room pointing at
        a live object with nobody in it. Every liveness test in the runner then
        said "a room exists" — _model_to_client parks on `self.room is not
        None`, hear() fans audio to an empty target list, each turn burns its
        full 45 s floor timeout — while the participant talked to nobody for the
        rest of the session and the encounter still looked complete afterwards.
        A failure now leaves self.room at None, which _enter can see and act on.
        """
        await self._close_room()
        agents = self._resolve_agents()
        # The scene's framing goes into the LEAD's connect-time brief on a
        # family that will read no brief after it (see _fold_opening). It has
        # to happen before the room builds its sessions, because
        # `instructions_for` is read at connect and never again there.
        if agents:
            self._fold_opening(agents[0], group=True)
        room = GroupRoom(
            agents,
            instructions_for=lambda a: self._instructions_for(a),
            voice_for=lambda a: self._voice_for(a),
            # Offered, not imposed: GroupRoom._member_tools drops it on a
            # family whose row says member_tools=False (native-audio, which
            # calls end_conversation constantly and turns every call into an
            # empty turn -- origin/main 5a45420). On every other route the
            # tool stays, which is where our END_SEGMENT_TOOL wiring was
            # measured working.
            tools=[END_SEGMENT_TOOL],
            # A member the room finds deaf (a send to a socket the gateway
            # closed) is rebuilt (pipeline 2026-10-14a); the scribe is not.
            on_lost=self._on_room_channel_lost,
        )
        self._opening_room = room
        room.session_id = getattr(self.session, "id", None)
        try:
            await room.open()
        except Exception as exc:  # noqa: BLE001, re-raised for _enter to contain
            # open() has already closed whatever did connect. Record the loss
            # here so a room that never opened is dated in events.jsonl in its
            # own right, rather than being a gap only the caller's error line
            # hints at.
            self.session.store.event(
                "voice_error", where="open_room",
                interaction=self._interaction_id(),
                agents=[a.id for a in agents], message=redact_key(str(exc)),
            )
            await self._encounter_event(
                "voice_error", detail=f"open_room: {exc}", severity="error",
            )
            raise
        finally:
            self._opening_room = None
        self.room = room
        if getattr(room, "hearing", None) is not None:
            room.hearing.on_error = self._on_room_hearing_error
        # A fresh room brings a fresh scribe, so the participant channel is
        # whole again.
        self._scribe_lost = False
        # Words spoken to the last room are not a turn for this one to route.
        self._unrouted_user_texts = []
        self._unreliable_arrivals = []
        # Nor are they this room's conversation: its members have heard none
        # of it, so a member rebuilt here is seeded with this room's alone.
        self._room_heard = []
        self._dropped_unanswered = {}
        self._resume_dropped = {}
        self._member_seated_at = {}
        self._member_seeded_seq = {}
        self._room_lost_said = False
        self.session.store.event(
            "group_room_opened", agents=[a.id for a in agents],
            **({"turn_gate": _realtime.turn_gate_provenance(
                room.model, room_text_relay=room.hearing is not None)}
               if room.caps and room.caps.relay_participant_as_text else {})
        )
        # One pump per character, so a reply is attributed to whoever produced
        # it rather than to whoever happens to hold a shared session.
        self._member_states = {a.id: _MemberState() for a in agents}
        for a in agents:
            rt = room.session_for(a.id)
            if rt is not None:
                self._spawn_pump(self._pump_member(a, rt))
        if room.scribe is not None:
            self._spawn_pump(self._pump_scribe(room.scribe))
        # Nobody speaks until the participant has (_await_participant).

    def _spawn_pump(self, coro) -> None:
        """Start a relay pump, with its exceptions logged rather than lost.

        self._pumps is only ever cancelled, never inspected, so a pump that
        raised used to die into an untracked task and take its character's
        transcript with it, silently. A pump ending is a fact about the record —
        it is where a channel stops — so it is written either way.
        """
        task = asyncio.ensure_future(coro)
        self._pumps.append(task)
        task.add_done_callback(self._on_pump_done)

    def _on_pump_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.session.store.event(
                "voice_error", where="pump", message=redact_key(str(exc))
            )
            self._encounter_event_soon(
                "voice_error", detail=f"pump: {exc}", severity="error"
            )

    def _respawn_member_pumps(self) -> None:
        """Give every live member of a KEPT room a live relay again.

        _member_turns is the pump's own liveness registry: it publishes itself
        there on entry and removes itself in its finally, so an agent missing
        from it has no pump. A member can lose its pump and keep its session —
        that is what ending a conversation with the end_conversation tool used
        to do — and the room is then carried into the next interaction with a
        character who cannot be heard, while give_floor still reports success
        and their planted beat is still recorded as fired.
        """
        room = self.room
        if room is None:
            return
        for a in room.agents:
            rt = room.session_for(a.id)
            if rt is None or rt.ws is None:
                continue
            if a.id in self._member_turns:
                continue
            self.session.store.event("member_pump_respawned", agent_id=a.id)
            self._spawn_pump(self._pump_member(a, rt))

    def _spawn_group_turn(self, coro) -> None:
        """Run a coroutine that takes the room's floor, tracked so it can be
        cancelled at an interaction change.

        Every in-flight group turn has to be tracked: a single reference would
        be overwritten by a fast second turn, orphaning whichever task holds
        self._floor for the full 45 s timeout. Exceptions are logged rather
        than left for asyncio to report at garbage-collection time.
        """
        task = asyncio.ensure_future(coro)
        self._group_turn_tasks.add(task)
        task.add_done_callback(self._on_group_turn_done)

    def _on_group_turn_done(self, task: asyncio.Task) -> None:
        self._group_turn_tasks.discard(task)
        # A queued task can take the floor and start its transcript wait
        # before this callback runs. Keep that task's waiting flag intact.
        # Routing clears it when ready; the final task also clears it here
        # if it ended before reaching that decision.
        if not any(not pending.done() for pending in self._group_turn_tasks):
            self._group_turn_waiting = False
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.session.store.event(
                "voice_error", where="group_turn", message=redact_key(str(exc))
            )
            self._encounter_event_soon(
                "voice_error", detail=f"group_turn: {exc}", severity="error"
            )

    def _cancel_group_turns(self) -> None:
        """Drop every in-flight group turn.

        A turn holds self._floor while it awaits _response_done; when the
        floor-holder's reply ends in end_conversation (the designed way a group
        interaction advances), that response_done is never processed, so
        without this cancel the task would keep the floor for the full 45s
        timeout and dead-air the first turn of the next interaction.
        Cancelling unwinds its `async with self._floor`, releasing the lock
        immediately.
        """
        hearing = getattr(getattr(self, "room", None), "hearing", None)
        if hearing is not None and hearing.active_turn is not None:
            hearing.active_turn.trigger_fired = None
        for gt in list(getattr(self, "_group_turn_tasks", ()) or ()):
            if not gt.done():
                gt.cancel()
        if hasattr(self, "_group_turn_tasks"):
            self._group_turn_tasks.clear()
        # NOT the steering reviews those turns leave running (issue #25). This
        # runs at every interaction change, and the auto-advance that closes an
        # interaction is spawned by the very turn whose review has just been
        # spawned beside it: cancelling reviews here dropped that turn's review
        # a few ms into a 0.8-11 s LLM call, every time, with nothing on the
        # record to tell it from a review that chose no change. A review needs
        # neither the floor nor the room; teardown cancels them
        # (_cancel_room_steers).

    def _cancel_room_steers(self, reason: str) -> None:
        """Cancel the room's steering reviews still pending, each with an
        auto_steer_cancelled event.

        Only teardown does this (_close_room once the encounter is closed).
        A cancelled review writes nothing of its own: no knob_set, and no
        auto_steer_error, because Session.auto_steer only catches Exception.
        Without this event a review dropped here reads exactly like one that
        looked and chose no change, which steering.review's contract says a
        failure must never do. `started` says whether it was inside the review
        (holding _room_steer_lock) or still queued behind another. Nothing is
        written while auto steering is off: such a task would have reviewed
        nothing."""
        tasks = [t for t in list(getattr(self, "_room_steer_tasks", ()) or ())
                 if not t.done()]
        if hasattr(self, "_room_steer_tasks"):
            self._room_steer_tasks.clear()
        running = getattr(self, "_room_steer_running", None)
        steering = bool(getattr(self.session, "auto_steering", False))
        # The one in its review first: the set has no order of its own.
        tasks.sort(key=lambda t: t is not running)
        for t in tasks:
            t.cancel()
            if steering:
                self.session.store.event(
                    "auto_steer_cancelled", reason=reason,
                    started=t is running, segment=getattr(self, "segment", None),
                )

    def _spawn_room_steer(self) -> None:
        """The room's post-turn steering review, run after the floor is
        released (issue #25; room pacing 2026-09-28a).

        _run_group_turn used to await _steer() while it still held
        self._floor, so a participant turn spoken meanwhile waited for the
        review (director_route to knob_set 0.8-1.2 s on 2026-09-24c) before
        its own routing could start. Nothing in the review needs the floor: a
        room's shifts re-brief nobody at that moment (knob_set is written
        delivered=False, by _steer, exactly as before), and the next
        _brief_member or the interaction re-brief is what carries them. What
        does change is which of those briefs that is: a review still running
        when the next turn briefs a member lands in the brief after it.

        One review at a time and in turn order (_room_steer_lock), so two
        reviews never read and shift the same knobs at once. Tracked, and
        NOT cancelled at an interaction change: the turn that closes an
        interaction spawns its own auto-advance right after its review, and
        that advance used to cancel the review mid-call (see
        _cancel_group_turns). A review that outlives the change writes its
        shifts delivered=False like any other, and the next _brief_member
        carries them. Teardown cancels what is left, on the record
        (_cancel_room_steers). Session.auto_steer still writes its own
        auto_steer_error; anything else a review raises is written as
        voice_error where="room_steer", as a group turn's is."""
        if self._closed:
            return

        async def review() -> None:
            async with self._room_steer_lock:
                if self._closed:
                    return
                self._room_steer_running = asyncio.current_task()
                try:
                    await self._steer()
                finally:
                    self._room_steer_running = None

        task = asyncio.ensure_future(review())
        self._room_steer_tasks.add(task)
        task.add_done_callback(self._on_room_steer_done)

    def _on_room_steer_done(self, task: asyncio.Task) -> None:
        self._room_steer_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.session.store.event(
                "voice_error", where="room_steer", message=redact_key(str(exc))
            )
            self._encounter_event_soon(
                "voice_error", detail=f"room_steer: {exc}", severity="error"
            )

    async def _save_open_participant_turn(self) -> None:
        """The page is gone: write the participant's last line before the room
        is torn down (#224).

        End closes the socket at once and sends nothing, so the participant's
        last turn is either still open (under the 900 ms of quiet that closes
        it: nothing was ever committed to the scribe) or committed with its
        transcript still on the way. Teardown used to expire that slot as
        missing and cancel the scribe's STT call, so the line stayed in
        user_audio.wav and never reached `user_turn`.

        This closes an open turn, then waits for the scribe's transcript for at
        most CLOSE_TRANSCRIPT_WAIT_S (default 3 s, closing the turn included)
        and records it. It routes
        nothing: the group turns are already cancelled (including one waiting
        out ROOM_RESUME_HOLD_S, which is never waited on here), so no
        character answers a line that nobody is left to hear. Only for rooms
        whose scribe transcripts go through the hearing (the cascade route);
        and never raises, a slow scribe must not cost the teardown.
        """
        room = self.room
        hearing = getattr(room, "hearing", None)
        if room is None or hearing is None:
            return
        try:
            wait = max(0.0, float(os.getenv("CLOSE_TRANSCRIPT_WAIT_S", "3")))
        except ValueError:
            wait = 3.0
        deadline = time.monotonic() + wait
        close_timed_out = False
        try:
            # It sends the pad and the commit to the scribe, and a send to a
            # stalled socket can block: the same deadline covers it.
            try:
                await asyncio.wait_for(
                    room.close_participant_turn(),
                    timeout=max(0.0, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                close_timed_out = True

            def owed() -> bool:
                return any(s.outcome == "pending" and s.event is None
                           for s in hearing.commits.values())

            while True:
                # The release loop stops at once on a closed runner, so it is
                # run here, in commit order, as each transcript arrives.
                await self._release_room_transcripts(room, closing=True)
                if not owed() or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.02)
            self.session.store.event(
                "open_turn_saved_on_close", still_owed=owed(),
                close_timed_out=close_timed_out,
                waited_s=round(wait - max(0.0, deadline - time.monotonic()), 2))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - teardown goes on without it
            self.session.store.event(
                "voice_error", where="save_open_turn",
                message=redact_key(f"{type(exc).__name__}: {exc}"))

    async def _close_room(self) -> None:
        # In-flight group turns go first, for the reason _cancel_group_turns
        # documents: one of them may be holding the floor.
        self._cancel_group_turns()
        # Teardown only (an interaction change closes a room with _closed
        # unset): the participant's last line, before the pumps and the scribe
        # go (#224).
        if self._closed:
            await self._save_open_participant_turn()
        # The steering reviews only at teardown. A room is also closed to be
        # rebuilt at an interaction change (_open_room) or left for a 1:1 one
        # (_enter); a review needs no room, and those let it finish.
        if self._closed:
            self._cancel_room_steers("teardown")
        # So does a brief reset still going out to one of its members (#216).
        for task in list((getattr(self, "_brief_resets", None) or {}).values()):
            if not task.done():
                task.cancel()
        # A member being rebuilt belongs to the room going away: its rebuild
        # closes whatever it opened as it is cancelled (_rebuild_member).
        for task in list((getattr(self, "_member_rebuilds", None) or {}).values()):
            if not task.done():
                task.cancel()
        if getattr(self, "_member_rebuilds", None):
            self._member_rebuilds.clear()
        self._dropped_unanswered = {}
        self._resume_dropped = {}
        # A reconnect note belongs to the room it was written in: a fresh
        # room's sessions are no reconnect, and a 1:1 one never was.
        if getattr(self, "_member_notes", None):
            self._member_notes.clear()
        for t in self._pumps:
            t.cancel()
        self._pumps = []
        room = self.room
        if room is not None and room.hearing is not None:
            # Preserve completed STT held behind a gap before teardown cancels
            # the hearing tasks. Acceptance still applies all transcript gates.
            room.hearing.closing = True
            room.hearing.expire_pending()
            await self._release_room_transcripts(room, closing=True)
        if self.room is not None and os.getenv("RT_DEBUG"):
            # Raw bridge events per member, for diagnosing route behaviour.
            try:
                sdir = self.session.store.dir
                for aid, rt in list(self.room.sessions.items()) + [("scribe", self.room.scribe)]:
                    if rt is None or not rt.debug_log:
                        continue
                    with open(sdir / f"raw_{aid}.jsonl", "w", encoding="utf-8") as fh:
                        for ts, et, raw in rt.debug_log:
                            fh.write(json.dumps({"t": round(ts, 3), "type": et, "raw": raw}) + "\n")
            except Exception:  # noqa: BLE001
                pass
        if self.room is not None:
            await self.room.close()
            self.room = None

    def _instructions_for(self, agent) -> str:
        prev, self.agent, self.agent_id = self.agent, agent, agent.id
        try:
            return self._instructions()
        finally:
            self.agent, self.agent_id = prev, prev.id

    def _voice_for(self, agent) -> str:
        return self._voice_of(agent)

    def _member_voice(self, agent) -> Optional[str]:
        """The voice a room member is actually speaking with.

        Off the live session where there is one, because that is the only place
        that knows what the gateway was given; resolved the same way it was
        chosen otherwise, for a member whose session has already gone.
        """
        rt = self.room.session_for(agent.id) if self.room is not None else None
        return getattr(rt, "voice", None) or self._voice_of(agent)

    # ── did the brief actually arrive? ─────────────────────────────────────
    async def _deliver_brief(self, rt, instructions: str) -> Optional[bool]:
        """Send a brief and answer whether the PLATFORM said it arrived.

        Every director path in this file — a planted beat, the opening of a
        group scene, a character switch, the steering re-brief — reaches the
        actor by one route: a mid-session session.update carrying the persona
        with the stage direction appended to it. The record was written when
        that send returned, which is to say when the bytes left this process,
        and that is not the same claim at all.

        On the Cornell gateway, probed 2026-09-10: gpt-realtime-2.1 answers a
        mid-session session.update with a session.updated frame, twice out of
        two. nto.gemini-live-2.5-flash answers the session.update sent at
        connect and answers nothing after it — three mid-session frames, zero
        acknowledgements, no error. So on the model the study is configured for
        today, every stage direction this file writes down as delivered was
        delivered to a socket and to nothing beyond it.

        Which is why the answer here has three values and not two. True is the
        platform acknowledging the update. False is the platform declining to,
        having been asked — a direction the actor demonstrably did not receive.
        None is this bridge being unable to tell, which is not the same as
        either and must not be recorded as one; an analyst reading a steering
        log has to be able to separate a direction that landed from one that
        did not, and neither from one nobody checked.

        The ack itself belongs to the bridge, not to the runner, so it is read
        off whatever the bridge offers: a truthy/falsey return from
        update_instructions, or a `last_update_acked` attribute beside it. A
        bridge with neither yields None, which is the honest answer for it.
        """
        ack = await rt.update_instructions(instructions)
        if not isinstance(ack, bool):
            ack = getattr(rt, "last_update_acked", None)
        if not isinstance(ack, bool):
            return None
        if ack is False:
            await self._report_unacked_steering()
        return ack

    async def _report_unacked_steering(
        self, *, agent_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        """Date, once, the moment this actor stopped receiving its directions.

        Once per encounter: on a model that acknowledges no mid-session update
        this is every direction, and a row per turn would bury the one fact it
        is there to carry. That fact is worth carrying because the encounter
        looks entirely healthy from every other angle — the actor talks, the
        participant is heard, the steering panel moves — while the planted
        beats that make the encounter scoreable are not reaching the actor and
        the session is being spent for nothing.

        Written to the record only. This belongs on the researcher's live
        channel as well, and _encounter_event is right there, but a kind with
        no label in static/researcher.html reaches a watching researcher as a
        raw event name — which two tests in test_final_console.py exist to
        prevent, from both sides. Adding `steer_unacked` to ENC_EVENT_LABEL is
        the other half of this, in a file this change does not own.

        WHICH MODEL, AND WHICH ACTOR. Both are arguments now, defaulting to
        what this method already assumed. The default answer — the runner's
        current character, and the model the PROCESS is on — is the right one
        on the 1:1 path and only there. A room is opened on ITS model, which
        need not be the process default (that is the whole of GroupRoom's
        `model=`), and the actor a direction failed to reach is a named member
        rather than whoever the runner happens to be pointing at between turns.
        A row that named the wrong model here would be the most misleading line
        in the file: it is the one an analyst reads to find out which family
        the encounter was unsteered on.
        """
        if self._unacked_reported:
            return
        self._unacked_reported = True
        model = model or realtime_model()
        self.session.store.event(
            "steer_unacked", agent_id=agent_id or self.agent_id,
            segment=self.segment, model=model,
        )
        # And onto the researcher's live strip, which is the half the docstring
        # above said was missing. The record alone is not enough for this one:
        # every other symptom of an unsteered encounter is invisible while it
        # runs — the audio is fine, the transcript is fine, the planted beats
        # are all logged as fired — so a researcher watching has nothing else
        # that could tell them the encounter they are collecting is worthless.
        # severity "error" rather than "warn" because there is no degraded
        # version of this: the independent variable is either reaching the actor
        # or it is not.
        self._encounter_event_soon(
            "steer_unacked", agent_id=agent_id or self.agent_id,
            severity="error",
            detail=f"{model} did not acknowledge the stage direction",
        )

    async def _pump_member(self, agent, rt) -> None:
        """Relay one character's events, holding replies until the floor is decided.

        The bridge fires its own reply on EVERY member session after the
        participant's speech + silence, before the director has chosen who
        speaks. The old pump discarded those and then asked the chosen member
        for a fresh reply with commit + response.create. That second request
        raced the first: glued text ("We do haveNo there's nothing..."), empty
        replies from a commit of padding silence, and members left wedged
        mid-response (Jordan cut at 1.2 s and mute for the rest of the scene).

        Now each pump HOLDS its member's auto-fired reply (audio + text) in
        memory. When the director grants that member the floor, the held reply
        is played from the start, no second generation. Members not granted
        the floor have their held reply dropped once it completes (or after a
        short grace period so a slow routing decision can still adopt it).
        """
        buf: List[str] = []
        # Per-member state kept mutable so the finalize task (spawned below) and
        # this loop share it: the async-for keeps consuming late transcript
        # deltas while the task waits them out. `barged_in` is the same kind of
        # latch as `suppressing`: it marks a reply whose turn has already been
        # closed elsewhere, so its response.done must not close it a second
        # time. _client_to_model sets it when the participant interrupts.
        #
        # `finalized` is the same latch for the ordinary path, and it is what
        # _pump's `self._speaking` has always done for the 1:1 pump. A reply the
        # gateway abandons mid-sentence now produces TWO response_dones — the
        # synthetic `interrupted` one that closes the turn, then the real one
        # when the gateway gets round to it — and without a latch the second
        # spawned a second finalize on the same buffer. The two raced: the
        # second read the full buffer, wrote the turn and cleared it, and the
        # first woke on an empty buffer and wrote the same reply again as
        # text="" with transcript_missing True. That flag exists to tell a rater
        # "the audio played but its text was lost", so hanging it on a turn that
        # never happened teaches raters to distrust the one signal that protects
        # them — and _turn_index, _turns_this_interaction and steering_pair all
        # double-counted besides.
        #
        # `settled` is not a latch but this reply's end-of-transcript gate: set
        # when the gateway's authoritative whole line lands, so the finalize can
        # stop waiting instead of inferring completeness from a second of
        # silence. Replaced with a fresh Event at each announce, because the one
        # the previous finalize is holding must not be set by this reply's line.
        #
        # `held` is the transcript of a reply that was being suppressed when it
        # gained the floor — the head of a line whose body the participant is
        # about to hear. See the suppression branch below.
        state = {"announced": False, "suppressing": False, "barged_in": False,
                 "finalized": False, "settled": asyncio.Event(), "held": [],
                 "audio_bytes": 0, "held_audio": bytearray()}
        held_audio_cap = int(HELD_AUDIO_MAX_S * _realtime.CLIENT_RATE) * 2
        # Published for the duration of this pump so the barge-in path can
        # reach this member's open turn; dropped in the finally so a dead
        # pump's buffer is never finalized.
        self._member_turns[agent.id] = (buf, state)
        # See _pump_events: the bridge's audio-absent clock is held while the
        # participant is talking, and the runner's VAD is the only thing that
        # knows. Members share the one microphone, so they share the one hook.
        rt.participant_speaking = lambda: bool(self.vad.active_within())
        # origin/main's per-member hold state, kept ALONGSIDE ours rather than
        # instead of it. Ours is the pump; this object is what her grant path
        # (_grant / adopt_member / _cancel_stale_holds) and her playback clock
        # read, and it is written from the branches below. Without it those
        # three would be dead code that never fires and the native-audio route
        # would lose the stale-hold cancel, which is the difference between a
        # member answering the next turn and never answering again.
        st = self._member_states.get(agent.id)
        if st is None:
            st = _MemberState()
            self._member_states[agent.id] = st
        # Why this member's stream ended, when it was not us (the bridge's
        # terminal `error`; pipeline 2026-10-14a, see _member_stream_ended),
        # and whether the gateway refused the session outright (a voice it
        # does not know), which a rebuild with the same voice would repeat.
        ended_why: Optional[str] = None
        ended_fatal = False
        try:
            async for ev in rt.events():
                etype = ev["type"]
                if etype in ("memory_op", "memory_op_error", "memory_op_late",
                             "memory_op_waited", "memory_op_skipped"):
                    # Room memory hygiene (pipeline 2026-10-01a): the outcome
                    # of an operation on this member's conversation, written
                    # down and nothing else. First, like cancelled_output
                    # below: none of it is output, and the floor branch
                    # further down would read any non-output frame arriving
                    # with the floor as the end of a held reply.
                    self._record_memory_event(agent.id, ev)
                    continue
                if etype == "memory_reply_unplayed":
                    # A reply the bridge discarded as it was named (a cut in
                    # a retry's window): never relayed, never a hold.
                    await _memory_forget(self, agent.id, ev.get("response_id"),
                                         reason="cut_floor_holder",
                                         why=ev.get("why") or "cut_before_named")
                    continue
                if etype == "cancelled_output":
                    # See _pump_events. Handled before everything below: it is
                    # not output of the reply now streaming, and the floor and
                    # suppression latches must not read it as such.
                    _record_cancelled_output(self.session.store, agent.id,
                                             self.segment, ev)
                    self._note_cancelled_output(ev)
                    if (state["barged_in"] and not state["announced"]
                            and not ev.get("late")):
                        # The barge-in's finalize is waiting on this reply's
                        # transcript, which was part of what was dropped.
                        state["settled"].set()
                    continue
                if etype == "transcript_missing":
                    # The 1:1 hold's signal (_hold_first_reply), nothing a
                    # member reads; below, a frame that is not output would
                    # read as the end of a held reply and drop its head.
                    continue
                has_floor = self.room is not None and self.room.speaking == agent.id

                # The bridge fires its own response after speech-plus-silence,
                # commit or not, on every session at once. Only the character
                # holding the floor may be heard; unsolicited responses are
                # cancelled and their events discarded, or the room becomes
                # three people talking over each other.
                #
                # `state["announced"]` counts as holding the floor, and that is
                # a fix, not a shortcut. `announced` is set on the first frame of
                # this reply that was RELAYED — so it can only be True for a
                # reply that had the floor when it started and that the
                # participant is, at this instant, listening to. Suppressing such
                # a reply because the floor moved underneath it does not stop
                # the character being heard: it amputates the tail of a sentence
                # already half-spoken, mid-word, and then drops the rest of the
                # text so the record does not even show what was lost. Measured
                # live on this branch: 2 of 19 relayed group turns, one of them
                # written to the record as "I just want to". The floor moves
                # between turns, so the overlap this allows is bounded by the
                # reply that was already playing, and the one path that MUST
                # still be able to cut a character off mid-sentence — the
                # participant interrupting — does not come through here at all
                # (see _client_to_model, which cancels the speaker directly).
                has_floor = (self.room is None
                             or self.room.speaking == agent.id
                             or state["announced"])
                if state["suppressing"] and st.refused:
                    # adopt_member refused this hold (a fragment, or no audio)
                    # and the grant asked for a fresh reply instead. The rest
                    # of the refused one is not that reply and must not be
                    # spliced in as its head when the floor arrives: it stays
                    # suppressed to its own response_done. Output under
                    # ANOTHER response id is the fresh reply arriving first;
                    # the refused one is then over as far as this pump cares.
                    #
                    # A response_done under another id is the same news: the
                    # fresh reply ended before sending a frame (0 ms room
                    # replies, S4A sims), and the gateway may never send the
                    # cancelled one's done at all (see cancel_response).
                    # Swallowed as the refused reply's end, it left the floor
                    # held with nothing finalized and the room silent for the
                    # whole group_turn_timeout. It now falls through to the
                    # ordinary finalize, which releases the floor. A done with
                    # no id cannot be told apart and is still swallowed; the
                    # gpt gateway names its replies.
                    frid = ev.get("response_id")
                    new_output = etype in ("agent_audio",
                                           "agent_transcript_delta")
                    new_end = etype == "response_done" and not ev.get("stale")
                    if ((new_output or new_end)
                            and frid and st.hold_id and frid != st.hold_id):
                        state["suppressing"] = False
                        state["held"] = []
                        state["held_audio"] = bytearray()
                        st.refused = False
                    else:
                        has_floor = False

                # If this agent gained the floor mid-response, stop suppressing:
                # the rest of the response is legitimately theirs to relay, and
                # the matching response_done must then finalize rather than be
                # swallowed. Keeping the latch would behead the reply and stall
                # the room for the full turn timeout.
                if state["suppressing"] and has_floor:
                    state["suppressing"] = False
                    # The hold's reply, named before the drop (memory, below).
                    out_rid = st.hold_id or st.memory_rid
                    out_text = "".join(state["held"]) or st.held_text()
                    # Ours is about to splice this hold in itself (below), so
                    # the mirror is spent. Left at "holding" it would be
                    # adopted a second time by the next _grant and the
                    # participant would hear the opening words twice.
                    st.drop("adopted_by_pump")
                    st.mode = "live"
                    if etype not in ("agent_audio", "agent_transcript_delta",
                                     "agent_transcript"):
                        # The floor arrived on the way OUT of this reply — its
                        # response_done, or an error. Nothing more of it will be
                        # relayed, so there is no turn for the held words to
                        # belong to, and announcing one here would put a line
                        # the participant never heard into the transcript.
                        state["held"] = []
                        # ...nor a line in the character's own memory: a grant
                        # that did not come through adopt_member (the silence
                        # probe's give_floor) reached a suppressed reply only
                        # at its end, and none of it was played (pipeline
                        # 2026-10-01a). Only at its done, when nothing more of
                        # it can be relayed; refused if any of it was played.
                        if etype == "response_done":
                            await _memory_forget(self, agent.id, out_rid,
                                                 why="floor_at_end",
                                                 text=out_text)
                    # The head of this line, spoken before the floor reached it.
                    # It used to be dropped, and the turn was then written with
                    # text="" and transcript_missing True while 1.5 s of the
                    # character's voice played — a flag that tells a rater "the
                    # audio played and its text was lost" hung on a line the
                    # runner was holding all along. Measured live: g3
                    # s_1789350511_879452 at t=66.98. Put it back at the front of
                    # the turn, and on the participant's screen, in the same
                    # order it was said.
                    held = "".join(state["held"])
                    state["held"] = []
                    held_audio = bytes(state["held_audio"])
                    state["held_audio"] = bytearray()
                    if etype not in ("agent_audio", "agent_transcript_delta",
                                     "agent_transcript"):
                        held_audio = b""
                    if held or held_audio:
                        if not state["announced"]:
                            state["announced"] = True
                            state["barged_in"] = False
                            state["finalized"] = False
                            state["settled"] = asyncio.Event()
                            st.new_turn()   # see the agent_audio branch below
                            await self._send({
                                "type": "assistant_started",
                                "agent_id": agent.id,
                                "agent_name": agent.name,
                            })
                        # The spliced reply is the hold's (memory hygiene:
                        # the played set and a cut name it by this).
                        st.line_rid = (out_rid or ev.get("response_id")
                                       or st.line_rid)
                    if held:
                        buf.append(held)
                        await self._send({
                            "type": "assistant_text_delta",
                            "text": held,
                            "agent_id": agent.id,
                        })
                    if held_audio:
                        # THE HALF-SECOND OF BEX (measured live 2026-09-14,
                        # S3C): the gateway delivers a reply many times faster
                        # than real time, so by the time the director's grant
                        # reached a member whose reply had auto-started, most
                        # of its audio had already gone past this pump and
                        # been thrown away — 13.0 s came from the gateway,
                        # 0.5 s reached the page (agent_audio_short, delivered
                        # fraction 0.051), under a 29-word caption. The head
                        # of the line is held now, like its words, and put out
                        # first, so the participant hears the sentence the
                        # caption shows.
                        self.session.store.append_assistant_audio(
                            held_audio, agent_id=agent.id)
                        state["audio_bytes"] = (state.get("audio_bytes", 0)
                                                + len(held_audio))
                        self._advance_play_cursor(agent.id, st, held_audio)
                        await self._send_bytes(held_audio)
                        if self.room:
                            await self.room.hear(held_audio, exclude=agent.id)
                        self.session.store.event(
                            "held_audio_relayed", agent_id=agent.id,
                            segment=self.segment,
                            audio_ms=len(held_audio) // 32)

                if (etype == "response_done" and state["suppressing"]
                        and st.mode == "holding"):
                    # The suppressed reply finished before the floor reached
                    # it. origin/main keeps it for HELD_REPLY_TTL so a slow
                    # routing decision can still play it instead of paying for
                    # a second generation; adopt_member is what reads this.
                    st.mode = "held_done"
                    st.done_at = time.time()
                    self.session.store.event(
                        "held_reply_available", agent_id=agent.id,
                        held_seconds=round(st.held_seconds(), 1))

                if etype in ("agent_audio", "agent_transcript_delta",
                             "agent_transcript") and not has_floor:
                    if not state["suppressing"]:
                        state["suppressing"] = True
                        # Memory hygiene (pipeline 2026-10-01a): this reply,
                        # by name, from the frame or else the bridge's reply
                        # in flight (a whole-line transcript names none).
                        crid = getattr(rt, "_response_created_id", None)
                        new_rid = ev.get("response_id") or (
                            crid if isinstance(crid, str) else None)
                        old_rid = st.hold_id or st.memory_rid
                        if (st.mode in ("holding", "held_done") and old_rid
                                and old_rid != new_rid):
                            # A hold nobody adopted or dropped, overwritten
                            # by this one: it was never played either.
                            await _memory_forget(self, agent.id, old_rid,
                                                 why="superseded",
                                                 text=st.held_text())
                        # The same moment, in origin/main's vocabulary: this
                        # member is HOLDING a reply nobody asked for. _grant
                        # and _cancel_stale_holds read that, and
                        # hold_started_at is what tells them whether the reply
                        # is an answer to the participant's current utterance
                        # or a stale reaction to a colleague.
                        st.begin_hold(ev.get("response_id"))
                        st.memory_rid = new_rid
                        self.session.store.event(
                            "unsolicited_response_suppressed", agent_id=agent.id
                        )
                        rt.pending_input = 0
                        try:
                            # The tail is kept: it is what this hold is made
                            # of, and what a grant can still adopt.
                            await rt.cancel_response(discard_tail=False)
                            # Where the cancel is honoured (the gpt route:
                            # 0.15-0.4 s of tail, diag track3 probe_cancel),
                            # the reply stops here and the hold is a fragment
                            # of it; on Gemini the cancel is inert and the
                            # hold goes on to be the whole reply.
                            st.cut_by_suppression = is_openai_realtime(
                                getattr(rt, "model", "") or "")
                        except Exception:  # noqa: BLE001
                            pass
                    # Kept, not relayed: if the floor reaches this reply before
                    # it ends, this is the only copy of its opening words. The
                    # cap is there because a suppressed reply can run for as long
                    # as the gateway wants to talk, and an unbounded list on a
                    # per-member pump is a leak with a 45-minute encounter to
                    # grow in.
                    if etype in ("agent_transcript_delta", "agent_transcript"):
                        if etype == "agent_transcript":
                            # The whole reply so far, every item's line
                            # (see _pump_events), so replacing is right.
                            state["held"] = [ev["text"]]
                        elif len(state["held"]) < 400:
                            # With the space an item boundary needs, as in
                            # the live branch below.
                            ev = {**ev, "text": _resume_seam(state["held"], ev)}
                            state["held"].append(ev["text"])
                    elif len(state["held_audio"]) < held_audio_cap:
                        # The voice of the held words, for the same reason and
                        # under the same cap in seconds (HELD_AUDIO_MAX_S).
                        state["held_audio"] += ev["pcm"]
                    # And the same chunks into the hold, ordered, for the case
                    # ours cannot serve: a suppressed reply that FINISHES before
                    # the floor reaches it. Ours splices a head into a reply
                    # still in flight; origin/main replays a completed one
                    # (adopt_member's held_done path) rather than paying the
                    # gateway for a second generation. Capped with ours so the
                    # hold cannot outgrow it.
                    if st.mode == "holding" and len(st.held) < 800:
                        if (etype == "agent_audio"
                                and st.held_seconds() < HELD_AUDIO_MAX_S):
                            st.hold(ev)
                        elif etype != "agent_audio":
                            # The type is kept: a whole-line agent_transcript
                            # replaces the held deltas (see _MemberState.hold).
                            st.hold({"type": etype, "text": ev["text"]})
                    continue

                if etype == "agent_audio":
                    if not state["announced"]:
                        state["announced"] = True
                        # A new reply has started, so any latch left over from
                        # the previous one is spent: neither may outlive its own
                        # response and swallow this turn's response.done.
                        state["barged_in"] = False
                        state["finalized"] = False
                        state["settled"] = asyncio.Event()
                        # A new reply: its playback clock and text start over, so
                        # heard_seconds is this turn's (see _MemberState.new_turn).
                        st.new_turn()
                        await self._send({
                            "type": "assistant_started",
                            "agent_id": agent.id,
                            "agent_name": agent.name,
                        })
                    # The reply this audio is (memory hygiene, 10-01a).
                    st.line_rid = ev.get("response_id") or st.line_rid
                    self.session.store.append_assistant_audio(ev["pcm"], agent_id=agent.id)
                    state["audio_bytes"] = state.get("audio_bytes", 0) + len(ev["pcm"])
                    self._advance_play_cursor(agent.id, st, ev["pcm"])
                    await self._send_bytes(ev["pcm"])
                    if self.room:
                        await self.room.hear(ev["pcm"], exclude=agent.id)

                elif etype == "agent_transcript_delta":
                    if ev.get("first") and state["finalized"] and buf:
                        # THE DOUBLED CAPTION (measured live 2026-09-14, S3C,
                        # Rafa): the gateway answered one participant turn
                        # twice, 1.5 s apart — the reply it auto-fired and the
                        # one the floor grant's commit drew — and the second
                        # reply's opening chunk landed while the first was
                        # still being written, so it was read as the first
                        # one's late transcript and appended to it: the page
                        # showed the line twice in one bubble, then an empty
                        # bubble under the second reply's audio. The bridge
                        # marks a reply's opening chunk (`first`); one that
                        # opens on a buffer a finalize already owns is a new
                        # reply, and gets a buffer and a turn of its own. The
                        # finalize keeps the list it was handed.
                        buf = []
                        self._member_turns[agent.id] = (buf, state)
                        state["finalized"] = False
                        state["announced"] = False
                        self.session.store.event(
                            "second_reply_split", agent_id=agent.id,
                            segment=self.segment)
                    if not state["announced"] and not buf:
                        # An EMPTY buffer is what makes this delta the start of
                        # a NEW reply rather than the closing one's transcript
                        # arriving late — the same test the agent_transcript
                        # branch below makes, and it belongs here even more,
                        # because a late DELTA is the ordinary case: transcript
                        # deltas arriving after response.done are the whole
                        # reason a grace period exists.
                        #
                        # Announcing on late text cleared `finalized` (and
                        # `barged_in`), so the real response.done behind the
                        # bridge's synthetic one spawned a SECOND finalize on
                        # the buffer the first was still grace-waiting on. The
                        # two raced, and the reply was written as two
                        # assistant_turns, the second empty and flagged
                        # transcript_missing — a flag that tells a rater "the
                        # audio played but its text was lost", hung on a turn
                        # that never happened. Reproduced from: audio, delta,
                        # response_done(interrupted), delta, response_done.
                        #
                        # It also stranded `announced` True and left this
                        # reply's `settled` gate in place, so the NEXT reply
                        # was never announced to the page and its finalize
                        # found an already-set gate and returned without
                        # waiting, recording that turn as its first fragment.
                        # P5.
                        state["announced"] = True
                        state["barged_in"] = False   # see agent_audio above
                        state["finalized"] = False   # see agent_audio above
                        state["settled"] = asyncio.Event()   # see agent_audio above
                        st.new_turn()   # see the agent_audio branch below
                        st.line_rid = ev.get("response_id")   # see agent_audio
                        await self._send({
                            "type": "assistant_started",
                            "agent_id": agent.id,
                            "agent_name": agent.name,
                        })
                    text = _resume_seam(buf, ev)
                    buf.append(text)
                    await self._send({
                        "type": "assistant_text_delta",
                        "text": text,
                        "agent_id": agent.id,
                    })

                elif etype == "reply_missing":
                    # This member was asked to speak (a floor grant, the scene
                    # open) and the gateway never began the reply. See the 1:1
                    # branch in _pump_events. The floor is released when the
                    # turn is NOT re-asked for, so the room's 45 s wait is
                    # never spent on a reply that is known not to be coming.
                    holds = self.room is None or self.room.speaking == agent.id
                    retried = await self._reply_missing(
                        rt, agent.id, ev, has_floor=holds)
                    if holds and not retried:
                        self._response_done.set()

                elif etype == "agent_transcript":
                    # The gateway's own end-of-transcript event, carrying the
                    # WHOLE line rather than a delta. It was being dropped on
                    # the floor while the finalizer guessed at completeness from
                    # a stream of fragments; take it as authoritative and
                    # replace the buffer, so a turn whose deltas arrived
                    # piecemeal after response.done is recorded in full instead
                    # of as its first fragment.
                    if not state["announced"] and not buf:
                        # Announce here too, exactly as the two branches above
                        # do. A reply delivered ONLY as a whole-line transcript
                        # (no deltas, no audio) was otherwise never announced:
                        # the client drops assistant text that arrives before
                        # assistant_started, so the character appeared to say
                        # nothing, and _finalize_member_async skips its grace
                        # wait entirely when announced is False — leaving the
                        # record and the screen disagreeing about whether this
                        # character spoke.
                        #
                        # An EMPTY buffer is what makes this a new reply rather
                        # than the closing one's transcript arriving late. The
                        # R6 case this branch exists for — a reply delivered
                        # only as a whole line, no deltas and no audio — has
                        # nothing in the buffer; a finalize that is still
                        # grace-waiting has its turn's text sitting in it.
                        # Clearing the finalize latch on late text let the real
                        # response.done behind it spawn a SECOND finalize on
                        # that same buffer, and the reply was written twice, the
                        # second copy empty and falsely flagged
                        # transcript_missing. That is P5 by another route, and
                        # reproducible from: audio, delta,
                        # response_done(interrupted), agent_transcript,
                        # response_done. Announcing on late text ALSO stranded
                        # `announced` True and this reply's `settled` gate in
                        # place, so the next reply went unannounced and its
                        # finalize returned on the stale gate without waiting
                        # for its own transcript.
                        #
                        # Late text keeps the OUTSTANDING finalize's gate on
                        # purpose, so setting it below hands that finalize the
                        # whole line at once instead of leaving it to time out
                        # on silence.
                        state["announced"] = True
                        state["barged_in"] = False   # see agent_audio above
                        state["finalized"] = False   # see agent_audio above
                        state["settled"] = asyncio.Event()   # see agent_audio above
                        st.new_turn()   # see the agent_audio branch below
                        await self._send({
                            "type": "assistant_started",
                            "agent_id": agent.id,
                            "agent_name": agent.name,
                        })
                    # The whole reply, every output item joined; see the 1:1
                    # branch.
                    buf[:] = [ev["text"]]
                    if state["announced"]:
                        # The line as the gateway says it was spoken, to the
                        # page as well as the record; see the 1:1 branch.
                        await self._send({
                            "type": "assistant_text_final",
                            "text": ev["text"], "agent_id": agent.id,
                            "items": ev.get("items") or 1,
                        })
                    # The gateway has declared this reply's transcript complete,
                    # so a finalize already grace-waiting on it can stop now
                    # instead of inferring the same thing from a second of
                    # silence. In a room that second was charged per speaker per
                    # turn: the floor and the next speaker wait on the same
                    # signal. See _await_transcript.
                    state["settled"].set()

                elif etype == "transcript_restreamed":
                    self.session.store.event(
                        "transcript_restreamed", agent_id=agent.id,
                        segment=self.segment)

                elif etype == "user_transcript":
                    # Member sessions hear the other characters too, so their
                    # input transcription mixes agent speech into the "user"
                    # channel. The scribe pump owns the participant transcript.
                    #
                    # EXCEPT on a route where colleagues arrive as TEXT: there a
                    # member hears only the participant, so its transcription is
                    # a clean second source and the scribe is no longer the only
                    # channel that can hear a turn. That is origin/main's rule
                    # (it gated on accepts_text_items, which on the merged table
                    # is true of every family; relay_colleagues_as_text is the
                    # column that actually means "colleagues arrive as text",
                    # and it is the same set of routes she measured). Restored
                    # 2026-09-15: the merge had kept her near-duplicate filter
                    # in _record_user_turn while dropping the second source it
                    # exists to reconcile, which left the filter with nothing to
                    # do but delete real speech.
                    # ...but NOT on the OpenAI route: its members are transcribed
                    # only when their buffer is committed, which happens at a
                    # floor grant rather than at each turn, so several turns
                    # arrive merged and late (7 captions for 5 utterances,
                    # 2026-09-18). The scribe is committed per turn there and
                    # is the reliable source.
                    if relays_colleagues_as_text(rt.model) and not is_openai_realtime(rt.model):
                        await self._record_user_turn(ev["text"], **_turn_meta(ev))
                    continue

                elif etype == "response_done":
                    # A reply boundary, which is the burst boundary for this
                    # member's console frames too: whatever went wrong during
                    # the reply is now a finished thing with a total, and the
                    # next reply's first fault is news again. Before any of the
                    # early continues below, because every one of them still
                    # ends this reply.
                    self._flush_console_repeats(f"room:{agent.id}")
                    if ev.get("stale"):
                        # A late done for a reply this pump has already closed
                        # out (see _pump's stale branch). It may clear a latch
                        # held on that reply; it never finalises, retries, or
                        # ends the reply now streaming.
                        if state["suppressing"]:
                            state["suppressing"] = False
                            st.refused = False
                            buf.clear()
                            state["held"] = []
                            state["held_audio"] = bytearray()
                        elif state["barged_in"]:
                            state["barged_in"] = False
                            if self.room is None or self.room.speaking == agent.id:
                                self._response_done.set()
                        elif state["finalized"]:
                            state["finalized"] = False
                            if self.room is None or self.room.speaking == agent.id:
                                self._response_done.set()
                        continue
                    if state["suppressing"]:
                        state["suppressing"] = False
                        st.refused = False
                        buf.clear()
                        # This reply ended while still suppressed, so its held
                        # opening words belong to nothing and must not be
                        # prepended to whatever this character says next.
                        state["held"] = []
                        state["held_audio"] = bytearray()
                        continue
                    if state["barged_in"]:
                        # The participant talked over this reply and
                        # _client_to_model already closed the turn, flagged,
                        # with whatever text had arrived. If the gateway does
                        # emit response.done for the cancelled response after
                        # all, writing the turn again would put the same words
                        # in the record twice. buf is deliberately NOT cleared
                        # here: the finalize task spawned at the barge-in owns
                        # it and is still collecting the late deltas.
                        state["barged_in"] = False
                        # Still release the floor if this member holds it, so
                        # the swallow can never be the reason a turn waits out
                        # its 45 s timeout.
                        if self.room is None or self.room.speaking == agent.id:
                            self._response_done.set()
                        continue
                    if state["finalized"]:
                        # A SECOND response_done for a reply whose turn is
                        # already being written. The gateway abandoning a reply
                        # mid-sentence (an `error` frame, a stall, the socket
                        # going away) makes voice/realtime.py close the turn out
                        # with a synthetic `interrupted` response_done, and the
                        # real response.done for the same reply can still arrive
                        # behind it — the bridge's own `_done_ids` cannot dedupe
                        # the pair because the synthetic one carries no response
                        # id. Spawning a second finalize on the shared buffer
                        # recorded one reply as two assistant_turns, the second
                        # empty and flagged transcript_missing. Swallow it, and
                        # do not clear buf: the finalize spawned below still
                        # owns it and is collecting the late deltas.
                        state["finalized"] = False
                        # Release the floor anyway, for the same reason the
                        # barge-in swallow above does.
                        if self.room is None or self.room.speaking == agent.id:
                            self._response_done.set()
                        continue
                    if ev.get("retry_reason") and state["announced"]:
                        # The gateway lost this member's voice. One retry, and
                        # only for the character who still holds the floor at
                        # this instant: `room.speaking` is read here, strictly,
                        # not the `announced` leniency has_floor allows above.
                        # That leniency lets a reply the participant is already
                        # hearing finish; a retry is a NEW response.create, and
                        # issued to a member the director has moved on from it
                        # would talk over whoever holds the floor now. A reply
                        # the participant barged in on never reaches here: the
                        # bridge withholds retry_reason for one it was told to
                        # cancel, and `barged_in` was swallowed above.
                        if await self._retry_reply(
                                rt, agent.id, ev,
                                has_floor=(self.room is None
                                           or self.room.speaking == agent.id)):
                            # The turn stays open on the page and in this pump
                            # (`announced` is left up); its text and audio start
                            # over, exactly as the 1:1 path does.
                            buf.clear()
                            state["audio_bytes"] = 0
                            state["held"] = []
                            continue
                    # Finalise OFF the pump: the gateway can deliver transcript
                    # deltas after response.done, and sleeping here would stop
                    # the async-for that fills buf. The task shares buf/state and
                    # observes those late deltas while the loop keeps consuming.
                    announced_now = state["announced"]
                    state["announced"] = False
                    # And the member state's own mark, set by _announce when
                    # a streaming hold was adopted (_flush_held): nothing
                    # else on that path takes it down, and left up it made
                    # every later barge-in on this member read its PREVIOUS
                    # turn's clock as the line cut off (see holder_heard).
                    st.announced = False
                    state["finalized"] = True
                    audio_now = state.get("audio_bytes", 0)
                    state["audio_bytes"] = 0
                    # Tracked like the 1:1 finalizes, so run()'s teardown can
                    # wait for a turn that is still settling instead of closing
                    # the store out from under it and dropping the last line of
                    # the encounter.
                    self._spawn_finalize(
                        self._finalize_member_async(
                            agent, buf, announced_now,
                            # R15: the bridge sets this on the response_done it
                            # synthesises for a reply the gateway abandoned
                            # mid-sentence. Dropping it here wrote a truncated
                            # delivery into the record as a complete one, and
                            # left the grace wait spending its full budget on a
                            # transcript that a dead session will never send.
                            interrupted=bool(ev.get("interrupted")),
                            settled=state["settled"],
                            audio_bytes=audio_now,
                            audio_unterminated=bool(
                                ev.get("audio_unterminated")),
                            retried=bool(ev.get("retried")),
                            reply_end=_reply_end(ev),
                            # The reply this turn is, for memory hygiene: the
                            # bridge names it on a current done; a synthetic
                            # done names none, and the clock's does.
                            response_id=ev.get("response_id") or st.line_rid,
                        )
                    )

                elif etype == "tool_call":
                    # END_SEGMENT_TOOL is on every room session whose family row
                    # allows member tools — which is every family EXCEPT
                    # native-audio, the one production runs (origin/main
                    # 5a45420: that route called end_conversation constantly and
                    # each call was an empty turn, so member_tools=False there
                    # and GroupRoom._member_tools hands those members nothing).
                    # This branch is therefore unreachable on the deployed
                    # route, and "an actor ending a group conversation advances
                    # the encounter" is not true there; the loss is recorded in
                    # REALTIME_FAMILIES and docs/migration-plan.md. Where the
                    # tool IS wired, an actor ending a group conversation must
                    # advance the encounter, not be dropped. Advance off-pump so
                    # _close_room cancelling this very pump cannot interrupt the
                    # advance mid-flight.
                    self.session.store.event(
                        "tool_call", name=ev.get("name"), segment=self.segment,
                        agent_id=agent.id,
                    )
                    # Kept by member, so the room turn that granted this
                    # member the floor can wait for the call to be answered
                    # before it asks the member to speak after all
                    # (_held_end_left_floor_silent).
                    self._end_call_tasks[agent.id] = asyncio.ensure_future(
                        self._advance_from_tool(agent.id, rt, ev))
                    # Keep relaying. Ending the pump here killed this character
                    # for the rest of a KEPT room: S4's working session and its
                    # close share a cast, so _enter takes the keep_room branch,
                    # re-briefs the same sessions and spawns no new pumps — and
                    # whoever called end_conversation was then mute for the whole
                    # next interaction while give_floor still reported success,
                    # so their planted beat was recorded as fired with nobody to
                    # speak it. The advance is already off-pump, which is all the
                    # comment above actually requires, and _close_room cancels
                    # this task explicitly when the room really is torn down.
                    continue

                elif etype == "error":
                    # Recorded per occurrence, reported to the console per
                    # burst, and never awaited here: this loop relays this
                    # character's audio to the participant a few lines above,
                    # so a researcher socket awaited here would sit on the
                    # participant's audio path once per member of the room.
                    self.session.store.event(
                        "voice_error", where=f"room:{agent.id}",
                        message=redact_key(ev["message"]),
                    )
                    self._voice_error_soon(
                        source=f"room:{agent.id}", gateway_text=ev["message"],
                        transient=bool(ev.get("transient")),
                        agent_id=agent.id,
                    )
                    if ev.get("fatal"):
                        ended_fatal = True
                    if ev.get("recoverable") or ev.get("fatal"):
                        ended_why = str(ev.get("message") or "")
        except asyncio.CancelledError:
            return
        finally:
            # Only if this pump is still the registered one: a room rebuilt for
            # the next interaction starts a fresh pump for the same agent id,
            # and a late teardown of the old one must not unregister the new
            # one's buffer and leave barge-in with nothing to close.
            if self._member_turns.get(agent.id) is not None and \
                    self._member_turns[agent.id][0] is buf:
                del self._member_turns[agent.id]
            # A burst still being counted when this pump ends must not die with
            # it. The stream that was failing is exactly the one whose total a
            # researcher never got to see otherwise.
            self._flush_console_repeats(f"room:{agent.id}")
        # The stream ended and nobody cancelled this pump: the socket is gone
        # under a live room. Teardown and a room rebuilt for the next
        # interaction cancel their pumps first, so they never reach here.
        self._member_stream_ended(agent, rt, why=ended_why, fatal=ended_fatal)

    async def _finalize_member_async(self, agent, buf: List[str], announced: bool,
                                     *, interrupted: bool = False,
                                     settled=None, audio_bytes: int = 0,
                                     audio_unterminated: bool = False,
                                     retried: bool = False,
                                     reply_end: Optional[dict] = None,
                                     cut_response_id: Optional[str] = None,
                                     response_id: Optional[str] = None
                                     ) -> None:
        """Grace-wait for a member's transcript, then close the turn.

        `cut_response_id` is the reply a barge-in cut off as the bridge
        named it, and is what the turn's text may be recovered from
        (_text_from_cancelled_output) exactly as before; `response_id` is
        the reply this turn is, for memory hygiene (pipeline 2026-10-01a),
        which a barge-in in the window after the reply's done can know only
        from the playback clock. Kept apart so the text recovery never sees
        an id it did not see before.

        Runs as its own task so the pump's async-for keeps advancing and can
        deliver the late transcript deltas this loop is waiting for.

        `interrupted` mirrors _finalize_turn's and has the same two sources: the
        participant talking over this reply (_client_to_model cancels it), and
        the gateway abandoning it mid-sentence, which arrives on the bridge's
        synthetic response_done. Neither kind of reply will emit the transcript
        events a completed one does (see RealtimeVoiceSession.cancel_response),
        so the full grace would be spent waiting for text that is not coming —
        and every second of it is a second the room's floor stays held. Take
        what has arrived, briefly, and record the turn as truncated.

        `settled` is this reply's end-of-transcript gate, held in the pump's
        per-member state: once the gateway's whole-line event has landed there
        is nothing left to wait for, and holding the floor to infer that from a
        second of silence delayed the room's next speaker on every single turn.

        The budget comes from TRANSCRIPT_GRACE_SECONDS, the same place
        _finalize_turn reads it. It used to be a hardcoded 2.5 s, which quietly
        broke the teardown wait in run(): that wait is bounded by
        TRANSCRIPT_GRACE_SECONDS + 1 s, so any deployment lowering the grace
        below 1.5 s bounded the wait BELOW the thing it was waiting for and
        dropped a room's last turn again — the exact failure the wait exists to
        prevent, back under a non-default setting and with the comment there
        still claiming otherwise.
        """
        if announced:
            grace = float(os.getenv("TRANSCRIPT_GRACE_SECONDS", "3"))
            await _await_transcript(
                buf, min(grace, 1.0) if interrupted else grace, settled=settled,
            )
        text = "".join(buf).strip()
        buf.clear()
        if interrupted and not text:
            # See _finalize_turn: a barge-in before any transcript arrived.
            text = self._text_from_cancelled_output(
                agent.id, text, cut_response_id,
                turn_audio.audio_ms(audio_bytes))
        if not announced and not text:
            # Nothing at all came back: release the floor quietly rather than
            # writing a blank turn — but ONLY if this agent actually holds the
            # floor, or a non-floor member's empty auto-fired response would
            # release the routed speaker mid-utterance.
            self.session.store.event(
                "empty_response", agent_id=agent.id, segment=self.segment
            )
            # A direction written FOR this character produced no speech at all.
            # Left pending it would be attached to whichever member finalises
            # next — a follow-up speaker is given the floor without a re-brief —
            # and encounter_record keys the pairing on the ACTOR, dropping
            # direction.agent_id, so the rater packet would show one character's
            # line carrying another character's beat and ESCI items with nothing
            # on the page to reveal the swap. The beat itself stands as fired:
            # the brief was delivered, which is the bar Contract 8 sets; only
            # the pairing is void.
            pending = self._pending_direction or {}
            if pending.get("agent_id") == agent.id:
                self.session.store.event(
                    "stage_direction_unperformed",
                    trigger_id=pending.get("trigger_id"),
                    interaction=pending.get("interaction"),
                    segment=self.segment,
                    agent_id=agent.id,
                    reason="empty_response",
                )
                self._pending_direction = None
                # The note is still in the member's prompt: if this reply is
                # asked for again, that row names the beat it may perform
                # (_rerequest_unheard_cut).
                cut = getattr(self, "_unheard_cut", None)
                if cut and cut.get("agent_id") == agent.id:
                    cut["trigger_id"] = pending.get("trigger_id")
            if self.room is None or self.room.speaking == agent.id:
                self._response_done.set()
            return
        await self._finalize_member(agent, text, interrupted=interrupted,
                                    audio_bytes=audio_bytes,
                                    audio_unterminated=audio_unterminated,
                                    retried=retried, reply_end=reply_end,
                                    response_id=response_id or cut_response_id)

    async def _advance_from_tool(self, agent_id: Optional[str] = None, rt=None,
                                 ev: Optional[dict] = None) -> None:
        """Advance the encounter from a room member's end_conversation call.

        In the last interaction the call is held until the ceiling like the
        1:1 one (_hold_to_ceiling), and answered with its output alone: the
        room's floor decides who speaks next, so no reply is asked for.
        Before the last interaction it is held the same way while planted
        beats are still unfired (_hold_for_unfired_beats, issue #217)."""
        try:
            if await self._hold_to_ceiling("end_conversation"):
                if agent_id:
                    self._held_end_calls.add(agent_id)
                if rt is not None and ev is not None:
                    await self._answer_held_call(rt, ev, agent_id=agent_id,
                                                 ask_reply=False)
                return
            if self._hold_for_unfired_beats(agent_id):
                if agent_id:
                    self._held_end_calls.add(agent_id)
                if rt is not None and ev is not None:
                    await self._answer_held_call(rt, ev, agent_id=agent_id,
                                                 ask_reply=False,
                                                 reason="unfired_beats")
                return
            if not await self._advance_segment():
                await self._send({"type": "encounter_complete"})
        except Exception as exc:  # noqa: BLE001
            self.session.store.event(
                "voice_error", where="advance_from_tool",
                message=redact_key(str(exc)),
            )
            await self._encounter_event(
                "voice_error", detail=f"advance_from_tool: {exc}",
                severity="error",
            )

    def _hold_for_unfired_beats(self, agent_id: Optional[str]) -> bool:
        """True when a room member's end_conversation call must NOT move the
        room to the next interaction: this is not the last interaction and
        planted beats here have not fired yet (issue #217).

        One call by any member used to advance the room at once and drop
        every beat still to come: in S4A on 2026-11-13/14 Chris's call at
        2:54 dropped three working-session beats, and Priya's and Chris's at
        2:30 and 2:44 dropped five (t8, t9, t10, t6, t3). The beats are what
        the encounter is scored on, so a character does not get to skip them.
        The call is held as the last interaction's is (answered with
        TOOL_CALL_CONTINUES, the floor decides who speaks) and the room
        carries on. Once the beats are spent a call advances as before, and
        so do _maybe_advance, the participant's move-on and the ceiling.

        Written per call as end_conversation_held, with the beats it would
        have dropped."""
        if self._is_last_segment():
            return False
        unfired = [t.get("id") for t in self._triggers()[self._trigger_idx:]]
        if not unfired:
            return False
        from .storage import encounter_timing
        elapsed = self._encounter_elapsed()
        if elapsed >= encounter_timing()["max_seconds"]:
            return False  # the ceiling's, as everywhere else
        self.session.store.event(
            "end_conversation_held", reason="unfired_beats",
            agent_id=agent_id, interaction=self._interaction_id(),
            segment=self.segment, unfired_triggers=unfired,
            elapsed_s=round(elapsed, 1),
        )
        return True

    async def _held_end_left_floor_silent(self, agent_id: str) -> bool:
        """True when the floor holder's whole reply was an end_conversation
        call that was held, so the participant's line drew no speech at all.

        Issue #181 (s_1794253712_581349, S4A, 2026-11-09): Chris answered the
        participant with the call alone at 294.8 s, it was held, the floor was
        released, and nobody was asked to speak. "Did you hear me?" drew the
        same from Dan, and the room then sat silent for 87 s until the
        participant pressed End. The call's output already tells the member
        the conversation goes on; what was missing is anybody asking it to
        say something. The room turn asks it, once (_run_group_turn).

        Waits, briefly, for the call to have been answered: a reply asked for
        while a function call is still open is refused on gpt. False when the
        member spoke before calling (the participant heard a line), when the
        call was not held (the encounter is moving on), or when the room is
        closing or changing interaction."""
        task = self._end_call_tasks.pop(agent_id, None)
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
            except Exception:  # noqa: BLE001 - the turn stands either way
                pass
        held = agent_id in self._held_end_calls
        self._held_end_calls.discard(agent_id)
        if not held or self._floor_reply_began:
            return False
        if self._closed or self.room is None:
            return False
        if self._advancing or self._transitioning:
            return False
        return True

    def _advance_play_cursor(self, agent_id: str, st, pcm: bytes) -> None:
        """THE SERVER-SIDE PLAYBACK CLOCK (origin/main 169310c).

        The gateway delivers a reply many times faster than real time, so
        "sent" and "heard" are different quantities and the gap is most of a
        turn. This is the only thing in the runner that knows where the
        PARTICIPANT is in the audio: `_play_cursor` is the wall-clock moment
        the last byte handed to the page will finish playing, advanced by the
        real duration of every chunk relayed (16 kHz mono PCM16 = 32000
        bytes/s).

        It has no counterpart in ours and answers a question ours could not:
        when the participant interrupts after the server-side turn is already
        over, how much of that line did they actually hear? See the
        playback_cut branch in _client_to_model, and _heard_seconds.

        It does NOT truncate the recorded text. Ours deliberately records the
        model's whole line and flags a shortfall (agent_audio_short) so a rater
        can tell a truncated delivery from a bad one; heard_seconds/heard_text
        sit BESIDE the full text rather than replacing it.
        """
        if not pcm:
            return
        now = time.time()
        start = max(now, self._play_cursor)
        if st is not None:
            if st.play_start is None:
                st.play_start = start
            st.relayed_bytes += len(pcm)
        self._play_cursor = start + len(pcm) / 32000.0
        RealtimeVoiceSessionRunner._note_play_span(self, start, self._play_cursor)
        if st is not None:
            st.play_end = self._play_cursor
            # Room memory hygiene: this reply has been heard from now on.
            _mark_played(self, agent_id, getattr(st, "line_rid", None))
        self._note_played({
            "agent_id": agent_id,
            "start": st.play_start if st is not None else start,
            "end": self._play_cursor,
            "text": "".join(st.text) if st is not None and st.text else
                    (self._last_played or {}).get("text", ""),
            # Which reply is playing, so a cut after its turn can name it
            # (rooms only; a 1:1 turn passes no member state).
            **({"response_id": getattr(st, "line_rid", None)}
               if st is not None else {}),
        })

    def _note_played(self, line: dict) -> None:
        """Make `line` the playback clock's latest (_last_played), keeping the
        few lines before it. A room reply can be queued on the page behind a
        line still playing there (a routed turn's first reply behind the last
        turn's last line), and a barge-in then has to name the line the
        participant was hearing, not the one waiting behind it (issue #48;
        see _cut_last_played)."""
        old = self._last_played
        if old is not None and old.get("start") != line.get("start"):
            self._played_lines = (self._played_lines + [old])[-3:]
        self._last_played = line

    # Chunks this close together are one stretch of playback.
    PLAY_SPAN_JOIN_S = 0.25

    def _note_play_span(self, start: float, end: float) -> None:
        """Extend the playback stretch `start` continues, or begin one."""
        spans = getattr(self, "_play_spans", None)
        if spans is None:
            spans = self._play_spans = []
        if spans and start <= spans[-1][1] + RealtimeVoiceSessionRunner.PLAY_SPAN_JOIN_S:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
            del spans[:-6]

    def _cut_play_spans(self, at: float) -> None:
        """A barge-in stopped the page at `at`: nothing it had scheduled
        after that plays."""
        for span in getattr(self, "_play_spans", None) or []:
            if span[1] > at:
                span[1] = max(span[0], at)

    async def _announce(self, agent, st) -> None:
        st.announced = True
        st.new_turn()
        await self._send({
            "type": "assistant_started", "agent_id": agent.id, "agent_name": agent.name,
        })

    async def _relay(self, agent, st, ev) -> None:
        if ev["type"] == "agent_audio":
            pcm = ev["pcm"]
            st.relayed_bytes += len(pcm)
            now = time.time()
            start = max(now, self._play_cursor)
            if st.play_start is None:
                st.play_start = start
            self._play_cursor = start + len(pcm) / 32000.0
            RealtimeVoiceSessionRunner._note_play_span(self, start, self._play_cursor)
            st.play_end = self._play_cursor
            # The adopt path's play clock: heard from now on (10-01a).
            _mark_played(self, agent.id, getattr(st, "line_rid", None))
            self.session.store.append_assistant_audio(pcm, agent_id=agent.id)
            await self._send_bytes(pcm)
            if self.room:
                await self.room.hear(pcm, exclude=agent.id)
        else:
            st.text.append(ev["text"])
            await self._send({
                "type": "assistant_text_delta", "text": ev["text"], "agent_id": agent.id,
            })

    async def _flush_held(self, agent, st) -> None:
        """The member was granted the floor: play what it already said."""
        held = st.take_held()
        st.mode = "live"
        await self._announce(agent, st)
        # The adopted reply is the hold's (memory hygiene, 10-01a).
        st.line_rid = st.hold_id or getattr(st, "memory_rid", None)
        self.session.store.event(
            "held_reply_adopted", agent_id=agent.id,
            held_seconds=round(len(b"".join(c for k, c in held if k == "audio")) / 32000, 1),
        )
        for kind, chunk in held:
            await self._relay(agent, st, {"type": "agent_audio", "pcm": chunk} if kind == "audio"
                              else {"type": "agent_transcript_delta", "text": chunk})

    async def adopt_member(self, agent_id: str) -> bool:
        """Grant path: adopt a held or completed reply if there is one."""
        st = self._member_states.get(agent_id)
        agent = next((a for a in self._resolve_agents() if a.id == agent_id), None)
        if st is None or agent is None:
            return False
        # The hold's reply and words, named before any drop below clears them:
        # a hold that is not adopted was never played, and is deleted from
        # the character's conversation (memory hygiene, pipeline 2026-10-01a;
        # _memory_forget, which refuses a reply that was played after all).
        hold_rid = st.hold_id or getattr(st, "memory_rid", None)
        hold_text = st.held_text()
        if st.mode in ("holding", "held_done") and st.hold_started_at < self._speech_started_at:
            # Began before the participant's current utterance: it is a
            # reaction to a colleague's audio, not an answer to the question.
            st.drop("stale")
            if st.mode == "holding":
                st.mode = "discarding"
            self.session.store.event("stale_held_reply_dropped", agent_id=agent_id)
            # A hold still streaming may yet be spliced in by the pump once
            # the floor reaches it; the delete then waits for its done, and
            # is withdrawn if any of it plays first (_mark_played).
            await _memory_forget(self, agent_id, hold_rid, why="stale",
                                 text=hold_text)
            return False
        if st.mode in ("holding", "held_done") and self._refuse_hold(agent_id, st):
            await _memory_forget(self, agent_id, hold_rid, why="refused",
                                 text=hold_text)
            return False
        if st.mode == "holding":
            await self._flush_held(agent, st)
            return True
        if st.mode == "held_done":
            if time.time() - st.done_at > float(os.getenv("HELD_REPLY_TTL", "12")):
                st.drop("stale")
                self.session.store.event("unsolicited_response_suppressed", agent_id=agent_id)
                await _memory_forget(self, agent_id, hold_rid, why="expired",
                                     text=hold_text)
                return False
            await self._flush_held(agent, st)
            await self._finish_live(agent, st)
            st.mode = "idle"
            return True
        return False

    def _refuse_hold(self, agent_id: str, st) -> bool:
        """True when a held reply must not be adopted as this member's turn
        (ROOM_ADOPT_GUARD): its suppression cancelled it on a route that
        honours a cancel, so it is a fragment the gateway stopped generating;
        or it finished with no audio at all, so adopting it records a line
        nobody heard. S4A 2026-09-23 wrote Priya's "That works for", audio_ms
        0, from a hold of both kinds. A hold still streaming on Gemini is not
        refused for having no audio YET: its audio may be on the way, and
        there the cancel is inert and the hold is the whole reply.

        The refusal is recorded with what was held, so nothing is lost; the
        grant then asks for a fresh reply (give_floor)."""
        if not _realtime.room_adopt_guard():
            return False
        audio_ms = int(round(st.held_seconds() * 1000))
        if st.cut_by_suppression:
            reason = "cancelled_by_suppression"
        elif st.mode == "held_done" and audio_ms == 0:
            reason = "no_audio"
        else:
            return False
        self.session.store.event(
            "held_reply_refused", agent_id=agent_id, segment=self.segment,
            reason=reason, mode=st.mode, audio_ms=audio_ms,
            text=st.held_text(), response_id=st.hold_id)
        if st.mode == "holding":
            # Still streaming: the pump keeps the rest of it suppressed.
            st.refused = True
            st.held = []
            st.mode = "discarding"
        else:
            st.drop("refused")
        return True

    async def _finish_live(self, agent, st) -> None:
        # Transcript deltas can trail the last audio chunk slightly.
        grace = time.time() + 2.5
        while not st.text and st.announced and time.time() < grace:
            await asyncio.sleep(0.15)
        text = "".join(st.text).strip()
        st.text = []
        st.announced = False
        rid = getattr(st, "line_rid", None) or st.hold_id
        self._note_played({
            "agent_id": agent.id, "start": st.play_start, "end": st.play_end, "text": text,
            "response_id": rid,
        })
        # The audio that was relayed for it (_flush_held counted it on the
        # same clock). Omitted, this path wrote audio_ms 0 for every adopted
        # completed reply, however much of it the participant heard.
        await self._finalize_member(agent, text, audio_bytes=st.relayed_bytes,
                                    response_id=rid)

    def _note_line_cut(self, agent_id) -> None:
        """#297: a playback_cut for the last character line's speaker means
        the participant did not hear that line to its end."""
        last = getattr(self, "_last_line_cut", None)
        if last is not None and agent_id and last.get("agent_id") == agent_id:
            last["cut"] = True

    def _cut_last_played(self, now: Optional[float] = None) -> Optional[dict]:
        """Write a playback_cut for the line still playing on the page
        (_last_played, on the playback clock): heard_seconds / total_seconds
        of that turn, and roughly the words that fit in what was heard, BESIDE
        the full line, never instead of it.

        The latest line is not always the one playing: one not yet begun is
        queued behind an earlier line, and that earlier line is the one the
        participant cut off (issue #48 (c): it was written as the queued
        line, heard 0.0, and the line actually cut had no cut at all).

        Returns that cut, with the unrounded seconds and the reply it names,
        for memory hygiene (_memory_after_cut, pipeline 2026-10-01a); None
        when nothing has played. The event is exactly what it always was.
        `now` is the barge-in's instant, so the lines queued behind this one
        (_queued_cuts) are read on the same clock reading."""
        now = time.time() if now is None else now
        lp = self._last_played or {}
        if (lp.get("start") or 0.0) > now:
            lp = next((line for line in reversed(self._played_lines)
                       if (line.get("start") or 0.0) <= now
                       < (line.get("end") or 0.0)), lp)
        heard = 0.0
        if lp.get("start") is not None:
            heard = max(0.0, now - lp["start"])
        total = (lp.get("end") or 0) - (lp.get("start") or 0)
        heard_text, _n, _words = _heard_share(lp.get("text") or "", heard, total)
        self._note_line_cut(lp.get("agent_id"))
        if lp.get("agent_id") and 0 < _n < _words:
            # Its speaker's history now ends partway through that line
            # (_grant, pipeline 2026-11-28a). Not a line nobody heard any of:
            # that one is deleted, and leaves no sentence to finish.
            getattr(self, "_cut_members", set()).add(lp["agent_id"])
        self.session.store.event(
            "playback_cut", agent_id=lp.get("agent_id"),
            segment=self.segment,
            heard_seconds=round(heard, 1),
            total_seconds=round(total, 1),
            heard_text=heard_text,
        )
        if not lp:
            return None
        return {"agent_id": lp.get("agent_id"),
                "response_id": lp.get("response_id"),
                "heard_s": heard, "total_s": total}

    def _play_clock_fields(self, st) -> dict:
        """This turn's span on the server's playback clock, for a room's
        assistant_turn: `play_clock_start` / `play_clock_end` in seconds from
        encounter start (the events' own clock), when the first and last byte
        relayed for this turn were due to play. Modelled from bytes, not
        heard: the page's own acks are the play_start / play_end events and
        turn_timing (P0), keyed by the same turn. Per turn since 2026-09-23e
        (see _MemberState.new_turn); empty when nothing was relayed."""
        started = getattr(self.session.store, "started_at", None)
        if (st is None or getattr(st, "play_start", None) is None
                or not isinstance(started, (int, float)) or not started):
            return {}
        end = st.play_end if st.play_end is not None else st.play_start
        return {"play_clock_start": round(st.play_start - started, 3),
                "play_clock_end": round(end - started, 3)}

    def _heard_seconds(self, st, now: Optional[float] = None) -> float:
        """How much of this turn's audio the participant has actually heard
        (by `now`, the moment of a cut, when given)."""
        if st.play_start is None:
            return 0.0
        end = st.play_end if st.play_end is not None else st.play_start
        now = time.time() if now is None else now
        return max(0.0, min(end, now) - st.play_start)

    async def _finish_interrupted(self, agent, st) -> None:
        """Close a turn the participant cut off, keeping only what was heard.

        Text streams well ahead of audio, so the buffer usually holds the whole
        sentence while only its first seconds were played. Keep roughly the
        words that fit in the relayed audio (about 2.5 words/second), so the
        record does not credit the character with lines nobody heard.
        """
        text = "".join(st.text).strip()
        heard_s = self._heard_seconds(st)
        words = text.split()
        keep = max(1, int(heard_s * 2.5)) if words else 0
        if keep < len(words):
            text = " ".join(words[:keep]) + "…"
        st.text = []
        st.announced = False
        self.session.store.event(
            "assistant_interrupted", agent_id=agent.id, heard_seconds=round(heard_s, 1),
        )
        await self._finalize_member(agent, text, interrupted=True)

    # ── room memory hygiene (pipeline 2026-10-01a) ─────────────────────────
    #
    # The policy half (the bridge's RealtimeVoiceSession.forget_reply is the
    # mechanism): which replies a room character's own conversation must lose
    # because the participant never heard them, and which words of a cut line
    # it keeps. Every entry point is guarded the way the room's own calls are
    # ("a dead member must not eat a turn"): a failure here is written down at
    # most, and never costs a turn, the pump, the microphone or the floor.

    def _memory_policy(self, rt) -> tuple:
        """(cut_memory, told_text) for a line of `rt`'s character: the knobs,
        in a room on the gpt route or (CASCADE_ROOM_MEMORY, 11-16b) the
        cascade route; 30a's ("keep", "generated") anywhere else, every 1:1
        encounter included."""
        if getattr(self, "room", None) is None or rt is None:
            return "keep", "generated"
        if not self._member_memory_active(rt):
            return "keep", "generated"
        return _realtime.room_cut_memory(), _realtime.room_told_text()

    @staticmethod
    def _member_memory_active(rt) -> bool:
        """room_memory_active for this member: on the cascade route the
        CASCADE_ROOM_MEMORY its room read when it configured the member
        (GroupRoom._configure_memory, 11-16b), so the policy and the
        member's item mirror never disagree; the model's answer elsewhere,
        and for a member nobody configured."""
        model = getattr(rt, "model", "") or ""
        flag = getattr(rt, "cascade_room_memory", None)
        if flag is not None and _realtime.family_of(model) == "cascade":
            return bool(flag)
        return _realtime.room_memory_active(model)

    def _memory_effective(self, rt) -> bool:
        """Whether this room member runs anything other than 30a
        (room_memory_effective on its model). Only then do its records carry
        the 10-01a fields (assistant_turn response_id / memory / told / ...,
        nudge_role on a retry), so that at keep / generated / user a room's
        records are 30a's as well as its frames, and on native-audio and
        Gemini rooms they always are."""
        if getattr(self, "room", None) is None or rt is None:
            return False
        try:
            return _realtime.room_memory_effective(
                getattr(rt, "model", "") or "",
                active=self._member_memory_active(rt))
        except Exception:  # noqa: BLE001 - a record field must never cost a turn
            return False

    def _memory_skip(self, agent_id, rid, reason, why, **extra) -> None:
        try:
            self.session.store.event(
                "member_memory_skipped", agent_id=agent_id,
                segment=self.segment, response_id=rid, reason=reason, why=why,
                **extra)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _memory_release(rt, rid) -> None:
        fn = getattr(rt, "release_memory", None)
        if fn is not None and rid:
            try:
                fn(rid)
            except Exception:  # noqa: BLE001
                pass

    def _memory_context(self, agent_id, **fields) -> dict:
        """What the bridge echoes back on the outcome, so the record is
        written in one place (_record_memory_event)."""
        try:
            interaction = self._interaction_id()
        except Exception:  # noqa: BLE001
            interaction = None
        return {"agent_id": agent_id, "segment": self.segment,
                "interaction": interaction, **fields}

    def _sweep_line_cuts(self) -> None:
        """A cut that waited a minute for a finalize that never came (a stale
        done for a reply already announced does not finalize it) is written
        down rather than kept. The backstop: _arm_cut_expiry normally lets
        such a cut go within seconds."""
        cuts = getattr(self, "_line_cuts", None)
        if not cuts:
            return
        now = time.time()
        for key, cut in list(cuts.items()):
            if now - cut.get("at", now) > 60.0:
                cuts.pop(key, None)
                self._memory_skip(key[0], key[1], cut.get("reason"),
                                  "never_finalized")
        while len(cuts) > 32:
            key = next(iter(cuts))
            cut = cuts.pop(key)
            self._memory_skip(key[0], key[1], cut.get("reason"), "never_finalized")

    def _arm_cut_expiry(self, key, cut) -> None:
        """Let a cut kept for a finalize go, with the reservation that holds
        its member's reply-starts, if no finalize with the line's text has
        taken it within the transcript grace and two seconds more: a line
        written without text (`no_text`, once an empty finalize was seen) or
        never written at all (`no_finalize`, a finalize that found nothing
        and returned early) must not hold the member for
        REALTIME_MEMORY_OP_TTL_S, nor lie in _line_cuts for a minute."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = (float(os.getenv("TRANSCRIPT_GRACE_SECONDS", "3"))
                 + _CUT_EXPIRY_MARGIN_S)

        def fire():
            try:
                cuts = getattr(self, "_line_cuts", None) or {}
                if cuts.get(key) is not cut:
                    return
                cuts.pop(key, None)
                rt = (self.room.session_for(key[0])
                      if self.room is not None else None)
                self._memory_release(rt, key[1])
                self._memory_skip(key[0], key[1], cut.get("reason"),
                                  "no_text" if cut.get("empty_seen")
                                  else "no_finalize")
            except Exception:  # noqa: BLE001 - never on the loop's account
                pass

        loop.call_later(max(0.0, delay), fire)

    async def _forget_unplayed(self, agent_id, rid, *, reason, why,
                               text=None) -> Optional[str]:
        """Delete reply `rid`, which was never played, from `agent_id`'s own
        conversation: a suppressed hold refused, stale, expired, superseded
        or dropped when the participant spoke (`hold_dropped`); a reply a
        re-brief cancelled (`rebrief_cancel`); a line blanked as narration
        with no audio relayed (`unvoiced`); a floor holder's reply cut off
        before any of it reached the page (`cut_floor_holder`). `text` is the
        generated text as the runner held it, for the record. Returns the
        bridge's answer, or None when nothing was asked of it."""
        rt = self.room.session_for(agent_id) if self.room is not None else None
        if self._memory_policy(rt)[0] != "replace":
            return None
        if rid in self._played_rids:
            self._memory_skip(agent_id, rid, reason, "played", dropped_why=why or None)
            return "played"
        if rid in self._memory_handled:
            return "already"
        fn = getattr(rt, "forget_reply", None)
        if fn is None:
            return None
        self._memory_handled[rid] = reason
        while len(self._memory_handled) > 256:
            self._memory_handled.pop(next(iter(self._memory_handled)))
        state = await fn(rid, keep_text=None, context=self._memory_context(
            agent_id, reason=reason, why=why or None, heard_text="",
            heard_ms=0 if reason == "cut_floor_holder" else None,
            heard_basis=None, generated_text=text or None, told="none",
            told_corrected=[]))
        if state in ("untracked", "unknown", "closed"):
            self._memory_skip(agent_id, rid, reason, state, dropped_why=why or None)
        return state

    async def _apply_line_memory(self, agent_id, rid, *, heard_text, heard_ms,
                                 basis, reason, generated_text, told,
                                 told_corrected, wpm=None, wpm_source=None) -> None:
        """Replace a cut line in its character's conversation by the words
        the participant heard, or delete it when they heard none."""
        while len(self._memory_handled) > 256:
            self._memory_handled.pop(next(iter(self._memory_handled)))
        rt = self.room.session_for(agent_id) if self.room is not None else None
        fn = getattr(rt, "forget_reply", None)
        if fn is None:
            # Between its old session and the new one (pipeline 2026-10-14a):
            # the new one is seeded with the heard words, if it is seeded after.
            self._memory_skip(agent_id, rid, reason,
                              "rebuilding" if self._rebuilding_stand_in(agent_id)
                              is not None else "untracked")
            return
        state = await fn(rid, keep_text=heard_text or None,
                         context=self._memory_context(
                             agent_id, reason=reason, why=None,
                             heard_text=heard_text or "", heard_ms=heard_ms,
                             heard_basis=basis, wpm=wpm, wpm_source=wpm_source,
                             generated_text=generated_text, told=told,
                             told_corrected=sorted(told_corrected or [])))
        if state in ("untracked", "unknown", "closed", "already"):
            # "already": its items are being, or were, handled by another
            # operation (an unplayed-reply deletion that got there first);
            # this cut's heard words are not put back on top of it.
            self._memory_skip(agent_id, rid, reason, state)

    async def _correct_told(self, agent_id, rid, line, heard_text, *,
                            reason=None) -> List[str]:
        """Correct a line its colleagues were told in full (GroupRoom
        .correct_told); _strip_context_echo learns the heard version too.
        Returns the colleagues a correction was sent (or queued) for; every
        other colleague is written down with why (member_memory_skipped,
        reason told_correction): it keeps the line as told."""
        fn = getattr(self.room, "correct_told", None) if self.room is not None else None
        if fn is None:
            return []
        try:
            states = await fn(line.get("agent_name") or agent_id,
                              agent_id, rid, heard_text)
        except Exception as exc:  # noqa: BLE001 - a dead member must not eat a turn
            states = {}
            self._memory_skip(None, rid, "told_correction", "raised",
                              speaker_id=agent_id, cut_reason=reason,
                              message=redact_key(repr(exc))[:200])
        if isinstance(states, dict):
            corrected = sorted(a for a, s in states.items()
                               if s in ("sent", "deferred"))
            for aid, s in sorted(states.items()):
                if s not in ("sent", "deferred"):
                    self._memory_skip(aid, rid, "told_correction", s,
                                      speaker_id=agent_id, cut_reason=reason)
        else:
            corrected = sorted(states or [])
        if heard_text:
            self._recent_told = (self._recent_told + [(agent_id, heard_text)])[-6:]
        return corrected

    async def _memory_cut_floor_holder(self, speaking_id, speaker, cut_rid,
                                       fin_rid, holder_heard, cut_st,
                                       heard_s: Optional[float] = None) -> None:
        """Case 1: the participant cut off the floor holder. Called from the
        barge-in itself, before the turn's finalize is spawned.

        Nothing of its reply reached the page (`cut_rid` named, nothing
        announced: grant to first audio was 5.09 s on gpt in the P5 S4A sim):
        the reply is deleted outright, here, since no finalize would ever
        reach it (an empty reply returns before _finalize_member_inner).

        Some of it did: the cut is kept for the finalize (_line_cuts), with
        the milliseconds heard on the playback clock at the instant of the
        cut, `heard_s`, the same reading the playback_cut beside it writes
        (0 for a reply still queued behind the line in front); and the reply
        is RESERVED on the speaker's bridge, synchronously, because the floor
        can come back before the finalize decides: the cancelled reply's
        stale response_done releases it at once (_pump_member's barged_in
        branch) while the finalize is still waiting for the transcript and
        telling the colleagues. A reply-start to this member waits for the
        decision (REALTIME_MEMORY_SETTLE_S at most)."""
        cut_mem, told_mode = self._memory_policy(speaker)
        if cut_mem == "keep" and told_mode == "generated":
            return
        if cut_rid and not holder_heard:
            if cut_mem == "replace":
                await self._forget_unplayed(speaking_id, cut_rid,
                                            reason="cut_floor_holder",
                                            why="not_relayed")
            return
        if not holder_heard:
            return
        if not fin_rid:
            self._memory_skip(speaking_id, None, "cut_floor_holder",
                              "no_response_id")
            return
        if heard_s is None:
            heard_s = 0.0
            if (cut_st is not None and cut_st.play_start is not None
                    and cut_st.play_start <= time.time()):
                heard_s = self._heard_seconds(cut_st)
        heard_ms = int(round(max(0.0, heard_s) * 1000))
        self._sweep_line_cuts()
        key = (speaking_id, fin_rid)
        cut = self._line_cuts[key] = {
            "reason": "cut_floor_holder", "heard_ms": heard_ms,
            "basis": "play_clock_wpm", "at": time.time(), "single": True}
        if cut_mem == "replace":
            reserve = getattr(speaker, "reserve_memory", None)
            if reserve is not None:
                reserve(fin_rid, context=self._memory_context(
                    speaking_id, reason="cut_floor_holder"))
        self._arm_cut_expiry(key, cut)

    def _queued_cuts(self, now: float, exclude=()) -> List[dict]:
        """The lines on the playback clock that had not begun to play when
        the participant cut in: queued on the page behind the line cut (a
        routed turn's first reply granted while the last turn's line was
        still playing, finished at ~5x real time; issue #48's shape). The
        page drops them all at assistant_interrupted, so nobody heard any of
        them, and each is a cut with nothing heard (`cut_queued`): deleted
        from its character's conversation, its told notes deleted. The floor
        holder's own reply (case 1's, by `exclude`) is never one of these."""
        out: List[dict] = []
        seen = {r for r in (exclude or ()) if r}
        for line in list(self._played_lines) + [self._last_played or {}]:
            rid = line.get("response_id")
            start, end = line.get("start"), line.get("end")
            if (not rid or rid in seen or not line.get("agent_id")
                    or start is None or start <= now):
                continue
            seen.add(rid)
            out.append({"agent_id": line["agent_id"], "response_id": rid,
                        "heard_s": 0.0,
                        "total_s": max(0.0, (end or start) - start)})
        return out

    def _queued_cuts_safe(self, now: float, cut=None, *exclude) -> List[dict]:
        """_queued_cuts at a barge-in, never at the microphone's cost: the
        line cut and the floor holder's own reply are never among them."""
        try:
            return self._queued_cuts(
                now, exclude=((cut or {}).get("response_id"),) + exclude)
        except Exception:  # noqa: BLE001
            return []

    async def _memory_after_cuts(self, cut, queued) -> None:
        """Cases 2 and 2b at one barge-in: the line playing, then each line
        queued behind it, every one guarded on its own."""
        for c, reason in ([(cut, "cut_still_playing")]
                          + [(q, "cut_queued") for q in queued or ()]):
            if not c:
                continue
            try:
                await self._memory_after_cut(c, reason=reason)
            except Exception:  # noqa: BLE001 - never at the microphone's cost
                pass

    async def _memory_after_cut(self, cut, *, reason) -> None:
        """Case 2: the participant talked over a line still playing on the
        page after its turn was over on the server (_cut_last_played's cut),
        or a line queued behind it (`cut_queued`, nothing heard). The line
        keeps playback_cut's share of its words in its character's
        conversation, and a colleague already told it in full has the told
        note corrected in place (deleted, when nothing was heard). A line not
        yet finalized (a barge-in between its response.done and the end of
        its finalize) gets the cut kept for that finalize, and a reservation
        as in case 1."""
        if not cut or not cut.get("agent_id") or self.room is None:
            return
        aid, rid = cut["agent_id"], cut.get("response_id")
        rt = self.room.session_for(aid)
        # A member being rebuilt has no session for the moment; the policy
        # for its line is still its room's (pipeline 2026-10-14a).
        cut_mem, told_mode = self._memory_policy(
            rt if rt is not None else self._rebuilding_stand_in(aid))
        if cut_mem == "keep" and told_mode == "generated":
            return
        if not rid:
            self._memory_skip(aid, None, reason, "no_response_id")
            return
        heard_s = float(cut.get("heard_s") or 0.0)
        total_s = float(cut.get("total_s") or 0.0)
        queued = reason == "cut_queued"
        if not queued and (total_s <= 0 or heard_s >= total_s):
            self._memory_skip(aid, rid, reason, "heard_whole")
            return
        key = (aid, rid)
        line = self._lines.get(key)
        if line is not None and not line.get("text"):
            self._memory_skip(aid, rid, reason, "no_text")
            return
        if line is None:
            self._sweep_line_cuts()
            kept = self._line_cuts[key] = {
                "reason": reason, "heard_s": heard_s, "total_s": total_s,
                "basis": "play_clock_share", "at": time.time(), "single": False}
            if cut_mem == "replace":
                reserve = getattr(rt, "reserve_memory", None)
                if reserve is not None:
                    reserve(rid, context=self._memory_context(aid, reason=reason))
            self._arm_cut_expiry(key, kept)
            return
        heard_text, n, words = _cut_share(line.get("text") or "", reason,
                                          heard_s, total_s)
        if n >= words:
            self._memory_skip(aid, rid, reason, "heard_whole")
            return
        heard_text = heard_text if n else ""
        # From now on this is what the room's characters hold of the line,
        # and what a member rebuilt later is given (pipeline 2026-10-14a).
        self._note_room_cut(aid, rid, heard_text, cut_mem=cut_mem,
                            told_mode=told_mode)
        corrected: List[str] = []
        if told_mode == "heard" and line.get("told") == "generated":
            if line.get("telling"):
                # Its tell is still going out; corrected the moment it is.
                line["correct_after_tell"] = heard_text
                line["correct_reason"] = reason
            else:
                corrected = await self._correct_told(aid, rid, line, heard_text,
                                                     reason=reason)
                line["told_corrected"] = corrected
            line["told"] = "heard" if heard_text else "none"
        if cut_mem == "replace" and rid not in self._memory_handled:
            self._memory_handled[rid] = reason
            await self._apply_line_memory(
                aid, rid, heard_text=heard_text,
                heard_ms=int(round(heard_s * 1000)), basis="play_clock_share",
                reason=reason, generated_text=line.get("text"),
                told=line.get("told"), told_corrected=corrected)

    def _memory_plan(self, agent, text, response_id, retry_head, *,
                     unvoiced: bool = False) -> dict:
        """What a finalized line leaves in its character's conversation and
        tells its colleagues: synchronous, consuming a cut that landed before
        this finalize, and keeping the line for one that lands after.

        The heard words of a floor holder's line are the words of the line
        that fit in the playback clock's milliseconds at the moment of the
        cut (the reading its playback_cut writes), at the character's own
        speaking rate: turn_audio.heard_estimate with _heard_wpm, the
        estimator and rate of assistant_turn's heard_text, on the playback
        clock instead of the bytes relayed (the gateway delivers about five
        times faster than real time, so the relayed bytes are most of the
        line by the time a participant cuts in, and assistant_turn's
        heard_text is the upper bound it always was). A line cut while still
        playing keeps playback_cut's own share; a queued one keeps nothing.
        What a character keeps is on the record as memory_text here and
        heard_text / heard_ms on member_memory_replaced. Any failure keeps
        the line whole and tells it as before.

        `unvoiced`: the line was blanked as narration with no audio and its
        reply deleted from the character's conversation (_finalize_member),
        so the turn says memory "deleted"."""
        told0 = "generated" if (getattr(self, "room", None) is not None
                                and text) else "none"
        plan = {"memory": "whole", "told_text": text, "told": told0,
                "mem_text": None, "heard_ms": None, "basis": None,
                "cut": None, "estimate": {}, "effective": False}
        try:
            rt = self.room.session_for(agent.id) if self.room is not None else None
            if rt is None:
                # The line its session went in the middle of, finalized while
                # the member is rebuilt (pipeline 2026-10-14a): the room's
                # policy, not 30a's for want of a session.
                rt = RealtimeVoiceSessionRunner._rebuilding_stand_in(self, agent.id)
            plan["effective"] = self._memory_effective(rt)
            cut_mem, told_mode = self._memory_policy(rt)
            key = (agent.id, response_id) if response_id else None
            cuts = getattr(self, "_line_cuts", None)
            cut = cuts.get(key) if (key and cuts) else None
            if cut is not None and not text and not cut.get("single"):
                # Written without text, and the other finalize of this line
                # (the barge-in's and the pump's share one buffer) may still
                # bring it: left for that one, and let go by _arm_cut_expiry
                # if none does.
                cut["empty_seen"] = True
                cut = None
            elif cut is not None:
                cuts.pop(key, None)
                why = "no_text" if not text else ("retry_head" if retry_head else None)
                if why:
                    self._memory_release(rt, response_id)
                    self._memory_skip(agent.id, response_id, cut["reason"], why)
                    cut = None
            if cut is not None:
                if cut["reason"] == "cut_floor_holder":
                    wpm, src = self._heard_wpm(agent.id)
                    est = turn_audio.heard_estimate(text, cut["heard_ms"], wpm)
                    mem_text, n, total = (est["heard_text"], est["heard_words"],
                                          est["generated_words"])
                    heard_ms = int(cut["heard_ms"])
                    estimate = {"basis": "play_clock_wpm", "heard_ms": heard_ms,
                                "heard_words": n, "generated_words": total,
                                "wpm": est["wpm"], "wpm_source": src}
                else:
                    mem_text, n, total = _cut_share(text, cut["reason"],
                                                    cut["heard_s"], cut["total_s"])
                    heard_ms = int(round(cut["heard_s"] * 1000))
                    estimate = {"basis": "play_clock_share", "heard_ms": heard_ms,
                                "total_ms": int(round(cut["total_s"] * 1000)),
                                "heard_words": n, "generated_words": total}
                if n >= total:
                    self._memory_release(rt, response_id)
                    self._memory_skip(agent.id, response_id, cut["reason"],
                                      "heard_whole")
                else:
                    mem_text = mem_text if n else ""
                    plan.update(cut=cut, heard_ms=heard_ms,
                                basis=estimate["basis"], estimate=estimate)
                    if cut_mem == "replace":
                        plan["memory"] = "replaced" if mem_text else "deleted"
                        plan["mem_text"] = mem_text
                    else:
                        self._memory_release(rt, response_id)
                    if told_mode == "heard":
                        plan["told_text"] = mem_text
            elif unvoiced and cut_mem == "replace":
                plan["memory"] = "deleted"
            told_text = plan["told_text"]
            plan["told"] = ("none" if not (self.room is not None and told_text)
                            else ("heard" if told_text != text else "generated"))
            lines = self._lines
            if key and text:
                lines.pop(key, None)
                lines[key] = {"text": text, "told": plan["told"],
                              "memory": plan["memory"], "agent_name": agent.name,
                              "telling": bool(self.room is not None and told_text)}
            elif key and key not in lines:
                # Written with no text: a later cut has no words to keep, and
                # says so (never over a line that has its text).
                lines[key] = {"text": "", "told": "none", "memory": plan["memory"],
                              "agent_name": agent.name, "telling": False}
            while len(lines) > 32:
                lines.pop(next(iter(lines)))
        except Exception:  # noqa: BLE001 - the turn is written whatever happens here
            plan = {"memory": "whole", "told_text": text, "told": told0,
                    "mem_text": None, "heard_ms": None, "basis": None,
                    "cut": None, "estimate": {}, "effective": plan.get("effective", False)}
        return plan

    def _record_memory_event(self, agent_id, ev) -> None:
        """A bridge memory outcome (see RealtimeVoiceSession.events), as the
        record's event. Never raises: this runs inside the member pump."""
        try:
            etype = ev.get("type")
            ctx = ev.get("context") or {}
            store = self.session.store
            if etype == "memory_op" and ev.get("kind") == "reply":
                store.event(
                    "member_memory_replaced",
                    agent_id=ctx.get("agent_id") or agent_id,
                    segment=ctx.get("segment", self.segment),
                    interaction=ctx.get("interaction"),
                    response_id=ev.get("response_id"),
                    reason=ctx.get("reason"), why=ctx.get("why"),
                    action=ev.get("action"),
                    items_deleted=ev.get("items_deleted") or [],
                    items_refused=ev.get("items_refused") or [],
                    items_kept=ev.get("items_kept") or [],
                    partial=bool(ev.get("partial")),
                    inserted_item_id=ev.get("inserted_item_id"),
                    previous_item_id=ev.get("previous_item_id"),
                    placement=ev.get("placement"),
                    insert_skipped=ev.get("insert_skipped"),
                    heard_text=ctx.get("heard_text") or "",
                    heard_ms=ctx.get("heard_ms"),
                    heard_basis=ctx.get("heard_basis"),
                    wpm=ctx.get("wpm"), wpm_source=ctx.get("wpm_source"),
                    generated_text=ctx.get("generated_text"),
                    deleted_text=ev.get("deleted_text") or "",
                    told=ctx.get("told"),
                    told_corrected=ctx.get("told_corrected") or [],
                    deferred=bool(ev.get("deferred")),
                    waited_s=ev.get("waited_s"))
            elif etype == "memory_op":
                deleted = ev.get("items_deleted") or ev.get("items_refused") or [None]
                store.event(
                    "told_line_corrected", agent_id=agent_id,
                    segment=self.segment, speaker_id=ctx.get("speaker_id"),
                    response_id=ev.get("response_id"), action=ev.get("action"),
                    deleted_item_id=deleted[0],
                    refused=bool(ev.get("items_refused")),
                    inserted_item_id=ev.get("inserted_item_id"),
                    previous_item_id=ev.get("previous_item_id"),
                    placement=ev.get("placement"),
                    insert_skipped=ev.get("insert_skipped"),
                    text=ctx.get("text") or "")
            elif etype == "memory_op_error":
                store.event(
                    "member_memory_error", agent_id=agent_id,
                    segment=self.segment, op=ev.get("op"),
                    item_id=ev.get("item_id"), response_id=ev.get("response_id"),
                    reason=ctx.get("reason") or ctx.get("kind"),
                    code=ev.get("code"), param=ev.get("param"),
                    message=redact_key(str(ev.get("message") or "")),
                    recovery=ev.get("recovery"),
                    retry_item_id=ev.get("retry_item_id"))
            elif etype == "memory_op_skipped":
                store.event(
                    "member_memory_skipped", agent_id=agent_id,
                    segment=self.segment, response_id=ev.get("response_id"),
                    reason=ctx.get("reason") or ev.get("kind"),
                    why=ev.get("why"), items_sent=ev.get("items_sent") or [])
            elif etype == "memory_op_late":
                store.event(
                    "member_memory_late", agent_id=agent_id,
                    segment=self.segment, before=ev.get("before"),
                    pending=ev.get("pending") or [],
                    waited_s=ev.get("waited_s"),
                    own_task=bool(ev.get("own_task")))
            elif etype == "memory_op_waited":
                store.event(
                    "member_memory_waited", agent_id=agent_id,
                    segment=self.segment, before=ev.get("before"),
                    waited_s=ev.get("waited_s"))
        except Exception:  # noqa: BLE001 - a record must never end the pump
            pass

    async def _pump_scribe(self, rt) -> None:
        """Relay the scribe's participant transcripts; swallow everything else.

        The scribe only ever hears the participant, so its input transcription
        is the clean user channel. The bridge auto-fires a response on any
        session after speech + silence, scribe included; those responses are
        cancelled unheard.

        Because it is the ONLY participant channel in a room — _pump_member
        deliberately discards its own user_transcript events — this pump ending
        is the end of the participant transcript for the rest of the encounter.
        It used to end without a word: an `error` event matched no branch, the
        generator finished, and the coroutine returned normally, so not even a
        done-callback would have seen anything. The encounter carried on
        recording perfect participant audio with no transcript, and every
        subsequent turn's steering_pair repeated the last utterance the scribe
        managed to hear as though the participant had just said it again. So the
        error is written, the end of the channel is dated, and _scribe_lost stops
        the record from asserting words nobody spoke.
        """
        cancelled = False
        # True from the moment this reply has been told to stop until its
        # response_done. See the cancel branch below.
        stopping = False
        # The scribe hears only the participant, so it counts their voiced
        # audio per commit for the transcript gate (see _record_user_turn),
        # and dates each commit by the VAD's speech start (issue #50).
        rt.voiced_bar = self.vad.effective_threshold
        rt.speech_began = lambda: self._speech_started_at
        # And starts the speech check as each commit goes out (pipeline
        # 2026-09-30a; _on_participant_commit).
        rt.on_commit = self._on_participant_commit
        try:
            async for ev in rt.events():
                etype = ev.get("type")
                if etype == "user_transcript":
                    if getattr(self.room, "hearing", None) is not None:
                        await self._queue_room_transcript(self.room, ev)
                    else:
                        await self._record_user_turn(ev["text"], **_turn_meta(ev))
                elif etype == "transcript_missing" and getattr(self.room, "hearing", None) is not None:
                    await self._queue_room_transcript(self.room, ev)
                elif etype in ("agent_audio", "agent_transcript_delta",
                               "agent_transcript"):
                    # Discarded either way — the `elif` is what keeps the scribe
                    # out of the participant's ears. The cancel is only there to
                    # stop the gateway generating the rest of a reply nobody
                    # will hear, so it is sent while there is a reply to stop
                    # and not once per frame of one.
                    #
                    # Unguarded this was a no-op for as long as nothing ever
                    # closed the scribe's buffer: a channel that is never
                    # committed is never answered, so there was nothing to
                    # cancel and nothing to see. Now that the participant's turn
                    # IS closed here (see _client_to_model), the scribe answers
                    # every turn, and one cancel per transcript frame put four
                    # or five `response_cancel_not_active` errors per
                    # participant turn into events.jsonl and onto the
                    # researcher console — 16 of them across three turns,
                    # measured on gpt-realtime-2.1 — which is a real channel's
                    # error stream filled with noise from a channel that is
                    # working correctly.
                    #
                    # Two conditions, because the session's own flag is not
                    # enough on its own. `responding` is down for a whole-line
                    # `agent_transcript` that lands after response.done — there
                    # is genuinely no reply left to cancel there — but it comes
                    # straight back UP on the next delta, because events() sets
                    # it on every response delta, auto-fired or asked for,
                    # before the event is yielded. A cancelled reply keeps
                    # delivering deltas on BOTH families (44 more were measured
                    # after one cancel on Gemini; on gpt-realtime the tail is
                    # shorter but real), so the flag alone still sent a cancel
                    # per delta and still drew two or three errors per turn.
                    # `stopping` is therefore a per-reply latch, cleared at
                    # response_done below, exactly as _pump_member's
                    # `suppressing` latch is: one cancel per reply, and the
                    # rest of that reply is simply dropped on the floor, which
                    # is all the pump was ever relying on.
                    if rt.responding and not stopping:
                        stopping = True
                        try:
                            await rt.cancel_response()
                        except Exception:  # noqa: BLE001
                            pass
                elif etype == "response_done":
                    rt.clear_response_state()
                    # Reply boundary: this reply is over, so the next one is
                    # allowed its own single cancel. A latch that outlived its
                    # response would leave the scribe generating a whole reply
                    # unchecked.
                    stopping = False
                    # Reply boundary: close out any burst of console frames the
                    # scribe's stream was producing, the same way the other two
                    # pumps do.
                    self._flush_console_repeats("scribe")
                elif etype == "error":
                    # Per-occurrence in the record, per-burst on the console,
                    # and dispatched rather than awaited — the participant's
                    # transcript is relayed from this same loop.
                    self.session.store.event(
                        "voice_error", where="scribe",
                        message=redact_key(ev["message"]),
                    )
                    self._voice_error_soon(
                        source="scribe", gateway_text=ev["message"],
                        transient=bool(ev.get("transient")),
                    )
        except asyncio.CancelledError:
            cancelled = True
            return
        finally:
            # Whatever the stream was doing when it ended, the count goes out.
            self._flush_console_repeats("scribe")
            # A cancel is _close_room tearing the room down deliberately, which
            # is not a lost channel; anything else is the socket going away
            # under a live encounter, which is.
            if not cancelled and not self._closed:
                self._scribe_lost = True
                self.session.store.event(
                    "scribe_pump_ended", segment=self.segment,
                    interaction=self._interaction_id(),
                )
                # The participant is still audible to nobody but the WAV from
                # here on, and on the console their transcript simply stops. A
                # researcher who sees this can end the encounter; one who does
                # not watches a participant apparently fall silent for the rest
                # of it, which is a rateable ESCI behaviour.
                #
                # Dispatched, not awaited, so that it queues BEHIND the burst
                # total the flush above just dispatched. Awaiting it here put
                # the channel's death on the strip above the count of the
                # errors that killed the channel — researcher.html renders in
                # arrival order and the two frames share a `t`, so nothing
                # downstream could put them back in the order they happened.
                self._encounter_event_soon(
                    "scribe_pump_ended",
                    detail="the room's participant transcription channel ended; "
                           "no participant turns will be recorded from here",
                    severity="error",
                )
                await self._send({
                    "type": "error",
                    "message": "The transcription channel was lost.",
                })

    async def _finalize_member(self, agent, text: str,
                               *, interrupted: bool = False,
                               audio_bytes: int = 0,
                               audio_unterminated: bool = False,
                               retried: bool = False,
                               reply_end: Optional[dict] = None,
                               response_id: Optional[str] = None) -> None:
        """Close one character's turn in a group room."""
        raw_text = text
        text = _clean_agent_text(text)
        # origin/main df1ab83, and taken unconditionally: both are cheap, both
        # only fire on text, and both are the visible symptom of the deployed
        # route. _strip_context_echo removes a colleague note the model parroted
        # back ("[Jordan says]: It's fine." in front of the actual reply);
        # _is_stage_direction catches "[Priya remains quiet.]", which is the
        # model narrating instead of speaking and is recorded as no reply
        # rather than as a line the participant heard.
        text = _strip_context_echo(
            text, [line for aid, line in self._recent_told
                   if aid != agent.id])
        # Drop a narrated lead-in before classifying the remaining speech:
        # '(Casey pauses.) I agree (for now)' is still a spoken reply.
        before_narration = text
        text = _strip_narration(text)
        deferral = False
        blanked = None
        if _is_deferral(text):
            ms = turn_audio.audio_ms(audio_bytes)
            deferral = _keep_deferral(ms)
            self.session.store.event("deferral_output", agent_id=agent.id,
                                     text=text, audio_ms=ms, kept=deferral)
            if not deferral:
                text = ""
                blanked = "deferral"
        # A standalone direction may have been stripped in full. Retain its
        # original text for the diagnostic, while recording no spoken reply.
        direction_text = text or before_narration
        if _is_stage_direction(direction_text):
            self.session.store.event("stage_direction_output",
                                     agent_id=agent.id, text=direction_text)
            text = ""
            blanked = "stage_direction"
        if (blanked and response_id and self.room is not None
                and turn_audio.audio_ms(audio_bytes) <= 0):
            # A line the record blanks as narration nobody heard (a deferral
            # with no audio relayed, a stage direction) was still generated
            # into the character's own conversation; none of it was played,
            # so it is deleted there too (pipeline 2026-10-01a). One whose
            # audio was relayed was heard, and stays.
            forgot = await _memory_forget(self, agent.id, response_id,
                                          reason="unvoiced", why=blanked,
                                          text=(raw_text or "").strip())
            unvoiced = forgot in ("sent", "deferred")
        else:
            unvoiced = False
        await self._finalize_member_inner(agent, text, interrupted=interrupted,
                                          audio_bytes=audio_bytes,
                                          audio_unterminated=audio_unterminated,
                                          retried=retried, reply_end=reply_end,
                                          deferral=deferral,
                                          response_id=response_id,
                                          unvoiced=unvoiced)

    async def _finalize_member_inner(self, agent, text: str,
                                     *, interrupted: bool = False,
                                     audio_bytes: int = 0,
                                     audio_unterminated: bool = False,
                                     retried: bool = False,
                                     reply_end: Optional[dict] = None,
                                     deferral: bool = False,
                                     response_id: Optional[str] = None,
                                     unvoiced: bool = False) -> None:
        """Close one character's turn in a group room.

        This was lost in a refactor once, and the symptom was total: every pump
        died with AttributeError at its first response.done, silently, so no
        reply ever reached the participant and every routed turn timed out.

        `interrupted` marks a turn the participant talked over, exactly as
        _finalize_turn marks it in a 1:1 encounter.

        `response_id` is the reply this turn is. On a room on the gpt route
        it is what memory hygiene (pipeline 2026-10-01a) works on: a cut that
        landed before this finalize (_line_cuts) is applied here, the
        character keeping only the heard words and its colleagues being told
        only those; the line is kept (_lines) for a cut that lands after.
        The director's history, the transcript broadcast, steering_pair and
        assistant_turn `text` keep the full generated line, as before.
        """
        text, retry_head = self._retry_head_if_empty(agent.id, text, retried)
        # Read the slot ONCE. It used to be read here for the `opening` test and
        # again below for the pairing, with an await between, so a brief that
        # landed in between paired this line with somebody else's direction.
        direction = self._pending_direction
        # A direction belongs to the character it was written for. The follow-up
        # speakers in _run_group_turn take the floor without a re-brief, so a
        # slot left standing by the owner's empty or lost reply would otherwise
        # be paired with the next member to finish — and encounter_record keys
        # the pairing on the actor and drops direction.agent_id, so the rater
        # packet would show Priya's line carrying Dan's beat and Dan's ESCI
        # items with nothing on the page to reveal it. An unowned beat (no
        # agent_id) belongs to whoever speaks, as it always did.
        if direction and direction.get("agent_id") not in (None, agent.id):
            self.session.store.event(
                "steering_pair_unmatched",
                trigger_id=direction.get("trigger_id"),
                direction_agent_id=direction.get("agent_id"),
                actor_agent_id=agent.id,
                segment=self.segment,
            )
            direction = None
        self._turn_index += 1
        # _maybe_advance's pacing gate counts conversational exchanges, and it
        # was calibrated on turns the participant prompted. Until pipeline
        # 2026-09-28b the room's unprompted opener was left out of it; nothing
        # speaks unprompted now, so every turn counts. A probe reply is
        # deliberately counted: when a participant has gone quiet the probes
        # are the only thing that moves the gate at all, and excluding them
        # would wedge that encounter in its first interaction for good.
        self._turns_this_interaction += 1
        # The actor has now spoken under the continuation note, which says "do
        # not greet again" — a one-off instruction, not a standing one. The
        # lead's folded opening (see _fold_opening) is spent the same way.
        self._scene_note = ""
        if self._opening_agent == agent.id:
            self._opening_note = ""
            self._opening_agent = None
        # And a rebuilt member's own note that the line dropped (pipeline
        # 2026-10-14a), the room's twin of _reconnect_note; but not by a line
        # finalized while the member is being rebuilt, which is the old
        # session's, the one its socket went in the middle of.
        notes = getattr(self, "_member_notes", None)
        if notes and agent.id not in (getattr(self, "_member_rebuilds", None)
                                      or {}):
            notes.pop(agent.id, None)

        if text:
            self.session.append_agent(agent.id, text)
            self._recent_agent_texts = (
                self._recent_agent_texts + [(time.time(), agent.id, text)]
            )[-6:]
            await self.session.broadcast({
                "type": "transcript", "role": "assistant",
                "agent_id": agent.id, "text": text,
            })
        if text and agent.id == self._kept_owed:
            # A said line from the member a kept turn went to; the turn's own
            # wait checks it, so an empty reply never pays the keep.
            self._kept_said = agent.id
        if agent.id != self._last_group_speaker:
            self._kept_streak = 0
        self._last_group_speaker = agent.id
        if not text:
            self.session.store.event(
                "transcript_missing", agent_id=agent.id, segment=self.segment
            )
            # The transcript broadcast above is inside `if text`, so a turn
            # that produced no text used to put nothing on the researcher's
            # screen at all: the character just went quiet, which reads as them
            # choosing not to speak rather than as the transcript being lost.
            # Say which it is while the encounter can still be stopped.
            await self._encounter_event(
                "transcript_missing", agent_id=agent.id,
                detail="the character spoke and no transcript arrived",
            )
        # Once the scribe is gone there is no participant channel, and repeating
        # the last utterance it managed to hear would make the record assert
        # that the participant said a specific sentence immediately before turns
        # they said nothing before. Say the channel was lost instead.
        delivered_ms = turn_audio.audio_ms(audio_bytes)
        cap_cut = _reply_end(reply_end)["cap_truncated"]
        # See _finalize_turn: a retry head's audio was the earlier attempt's.
        heard = ({} if retry_head else self._heard_fields(
            agent.id, text, delivered_ms, interrupted=interrupted,
            cap_truncated=cap_cut))
        self.session.store.event(
            "steering_pair",
            # Where this turn happened, stated on the TURN.
            #
            # It used to be carried only inside `direction`, and encounter_record
            # still reads it from there, so an actor turn that ran without a
            # stage direction arrived in the record with segment and interaction
            # both null. That is not a rare turn: an interaction's beats are
            # finite, and every turn after the last one is spent runs unsteered,
            # so the tail of every interaction loses its attribution — reliably,
            # and in the half of the record a rater reads by segment. Which
            # interaction a line belongs to is a fact about when it was spoken,
            # not about whether anyone was directing at the time.
            segment=self.segment,
            interaction=self._interaction_id(),
            direction=direction,
            actor={"agent_id": agent.id, "text": text,
                   # What the session was actually speaking with, not the
                   # scenario's `voice_id` — which on a group scenario is an
                   # ElevenLabs id that never reached the gateway, so the record
                   # named a voice the participant certainly did not hear.
                   "voice": self._member_voice(agent),
                   "transcript_missing": not text,
                   # Recording the turn is only half of it: a barge-in turn is
                   # a fragment of what the actor was briefed to say, and a
                   # rater comparing the direction to the line has to be able
                   # to tell a truncated delivery from a bad one.
                   "interrupted": interrupted,
                   # See _reply_end: the cap ended this line, not the actor.
                   "cap_truncated": cap_cut,
                   # See _finalize_turn.
                   "heard_text": heard.get("heard_text"),
                   "deferral": deferral},
            participant=None if self._scribe_lost else self._last_user_text,
            participant_channel="lost" if self._scribe_lost else "ok",
            # The line above was too short-voiced to trust (see
            # _record_user_turn); the steering review never read it.
            participant_low_confidence=self._last_user_low_confidence,
            # The page turn this line played as, the `turn` its play_start
            # ack and turn_timing name (not direction.turn, the director's
            # count): encounter_record dates the line by when it was heard,
            # which for a follow-up held behind a colleague can be seconds
            # after this is written (issue #50). None when it never reached
            # the page.
            page_turn=_timer(self).turn_of(agent.id),
        )
        # Only the slot this turn actually consumed is cleared: a direction
        # belonging to a character who has not spoken yet keeps waiting for them.
        if direction is not None and direction is self._pending_direction:
            self._pending_direction = None
        # The direction is spent with this line: the member goes back to its
        # plain brief before it speaks again (#216; pipeline 2026-11-15a).
        if direction is not None and direction.get("stage_direction"):
            RealtimeVoiceSessionRunner._spawn_brief_reset(self, agent, direction)
        # The playback clock's idea of what is currently in the participant's
        # ears. Written here because this is where the whole line is finally
        # known; the cursor itself was advanced chunk by chunk as it was sent.
        if (self._last_played or {}).get("agent_id") == agent.id:
            self._last_played["text"] = text
        # What this character's own conversation keeps of the line, and what
        # its colleagues are told (memory hygiene, pipeline 2026-10-01a).
        # Decided here, synchronously, before anything below awaits.
        plan = self._memory_plan(agent, text, response_id, retry_head,
                                 unvoiced=unvoiced)
        # #297: whether this line reached the participant whole. A cut that
        # lands later, while it is still playing, marks it in _note_line_cut.
        self._last_line_cut = {
            "agent_id": agent.id,
            "cut": bool(interrupted or plan.get("cut") is not None
                        or plan.get("memory") in ("replaced", "deleted")),
        }
        # Whether its speaker's own history now ends partway through this
        # line: only when the heard words replaced it (_grant, 2026-11-28a).
        cut_members = getattr(self, "_cut_members", set())
        if plan.get("memory") == "replaced":
            cut_members.add(agent.id)
        else:
            cut_members.discard(agent.id)
        self.session.store.event(
            "assistant_turn", agent_id=agent.id, text=text,
            segment=self.segment, transcript_missing=not text,
            interrupted=interrupted, retry_head=retry_head,
            # See _finalize_turn, and server/voice/turn_audio.py.
            audio_ms=delivered_ms,
            **_reply_end(reply_end),
            **self._play_clock_fields(self._member_states.get(agent.id)),
            # See _heard_fields. From the bytes relayed for this turn, not
            # from play_clock_*: the heard_text of a playback_cut is the
            # clock's estimate, and the two are kept apart on purpose.
            **heard,
            deferral=deferral,
            # The reply, what the character kept of it ("whole", or
            # "replaced" by / "deleted" for want of the heard words) and what
            # the others were told ("generated", "heard", "none"), as decided
            # now; a cut that lands after this, while the line is still
            # playing, is a later member_memory_replaced for the same
            # response_id. `memory_text` is the words kept and `told_text` the
            # words told, from the playback clock (`memory_estimate` says
            # how), never the relayed-audio `heard_text` above, which is an
            # upper bound. Only where the room runs anything but 30a
            # (_memory_effective): at keep / generated / user, and on every
            # native-audio and Gemini room, the turn is 30a's.
            **(_memory_turn_fields(response_id, plan)
               if plan.get("effective") else {}),
        )
        if not retry_head:
            self._note_speech_rate(agent.id, text, delivered_ms,
                                   interrupted=interrupted,
                                   cap_truncated=cap_cut)
        if not interrupted:
            self._note_audio_shortfall(agent.id, text, delivered_ms,
                                       audio_unterminated)
        if retried:
            self._note_retry_outcome(agent.id, text, delivered_ms,
                                     interrupted, audio_unterminated)
        # What the room's characters hold of this line, for a member the
        # gateway closes later (pipeline 2026-10-14a). Nothing is awaited from
        # the plan to here, nor until the tell below has chosen whom it tells.
        RealtimeVoiceSessionRunner._note_room_line(
            self, agent, text, response_id, plan)
        # origin/main ce8cdf4/df1ab83: tell the members that are NOT fanned this
        # character's audio what it just said, now that the line is finished.
        # GroupRoom.tell is itself gated on the family row, so on plain flash
        # (where colleagues are still fanned as audio) this is a no-op and the
        # measurement our fan-out counters were taken on is unchanged.
        # _recent_told is what _strip_context_echo checks a reply against.
        # What is told is plan["told_text"]: the line, or, for a line the
        # participant cut off, the words they heard (ROOM_TOLD_TEXT), and
        # nothing at all when they heard none of it.
        told_text = plan["told_text"]
        if self.room is not None and told_text:
            self._recent_told = (self._recent_told + [(agent.id, told_text)])[-6:]
            try:
                tell = self.room.tell
                if response_id and _accepts_kw(tell, "response_id"):
                    await tell(agent.name, told_text, exclude=agent.id,
                               response_id=response_id)
                else:
                    await tell(agent.name, told_text, exclude=agent.id)
            except Exception:  # noqa: BLE001 - a dead member must not eat a turn
                pass
        line = (getattr(self, "_lines", None) or {}).get(
            (agent.id, response_id)) if response_id else None
        if line is not None and line.get("telling"):
            line["telling"] = False
            pending = line.pop("correct_after_tell", None)
            if pending is not None:
                # Cut while still playing during the tell above: the note
                # just told in full is corrected now (_memory_after_cut).
                try:
                    corrected = await self._correct_told(
                        agent.id, response_id, line, pending,
                        reason=line.pop("correct_reason", None))
                    line["told_corrected"] = corrected
                except Exception:  # noqa: BLE001 - see the tell above
                    pass
        if (plan["cut"] is not None and response_id
                and plan["memory"] in ("replaced", "deleted")):
            # Before the floor can move (_response_done below); the bridge
            # sends it at the reply's response.done, and holds this member's
            # next reply-start until then (the reservation the barge-in made).
            try:
                self._memory_handled[response_id] = plan["cut"]["reason"]
                await self._apply_line_memory(
                    agent.id, response_id, heard_text=plan["mem_text"],
                    heard_ms=plan["heard_ms"], basis=plan["basis"],
                    reason=plan["cut"]["reason"], generated_text=text,
                    told=plan["told"], told_corrected=[],
                    wpm=plan["estimate"].get("wpm"),
                    wpm_source=plan["estimate"].get("wpm_source"))
            except Exception:  # noqa: BLE001 - memory must never cost a turn
                pass
        st = self._member_states.get(agent.id)
        if st is not None and st.mode in ("held_done", "discarding"):
            # A hold left over beside this turn was never played (10-01a).
            hrid = st.hold_id or getattr(st, "memory_rid", None)
            if hrid and hrid != response_id:
                await _memory_forget(self, agent.id, hrid, why="turn_finalized",
                                     text=st.held_text())
        if st is not None and st.mode in ("live", "held_done", "discarding"):
            st.drop("turn_finalized")
        await self._send({"type": "assistant_done", "agent_id": agent.id})
        # Measure the idle window from the end of this reply, not the
        # participant's last utterance, so the watchdog does not probe the
        # instant the agent stops talking.
        self._last_activity = time.time()
        # Only the floor holder finishing releases the turn: a non-floor
        # member completing must not wake _run_group_turn and hand the floor
        # onward while the routed speaker is still talking.
        if self.room is None or self.room.speaking == agent.id:
            self._response_done.set()

    def agent_order(self) -> List[str]:
        return [a.id for a in self._resolve_agents()]

    def _second_transcript_source(self) -> bool:
        """True when more than one session can transcribe the participant.

        Only in a ROOM, and only on a family whose members are told what a
        colleague said in text instead of being fanned its audio: there a
        member's input holds the participant and nobody else, so _pump_member
        forwards its transcripts as a clean second source (origin/main's rule).
        Everywhere else — every 1:1 encounter, and every room on plain flash —
        the scribe is the only channel and two transcripts of one utterance
        cannot happen. The near-duplicate filter in _record_user_turn is gated
        on this; see the comment there for what it did without it.
        """
        if self.room is None:
            return False
        if getattr(self.room, "caps", None) and self.room.caps.relay_participant_as_text:
            # The rollback restores the old multiple-source rule as well.
            return getattr(self.room, "hearing", None) is None
        model = getattr(self.rt, "model", "") or realtime_model()
        # ...and NOT on the gpt route, which relays colleagues as text too but
        # whose member transcripts _pump_member does not forward (see its
        # user_transcript branch): the scribe is the only source there, and
        # the filter was deleting a participant's "Priya, are you there?" as
        # a copy of their "Priya?" three seconds earlier.
        return _realtime.room_has_second_transcriber(model)

    async def _queue_room_transcript(self, room, ev: dict) -> None:
        hearing = room.hearing
        seq = ev.get("room_sequence")
        if seq not in hearing.commits:
            # Uncommitted test/gateway transcripts keep the acceptance path.
            if ev.get("type") == "user_transcript":
                await self._record_user_turn(ev["text"], **_turn_meta(ev))
            return
        slot = hearing.commits[seq]
        if slot.seen:
            return
        slot.seen = True
        slot.event = ev
        hearing.spawn(self._release_room_transcripts(room))

    def _on_room_hearing_error(self, exc: Exception) -> None:
        self.session.store.event("voice_error", where="room_hearing",
                                 message=redact_key(f"{type(exc).__name__}: {exc}"))

    async def _release_room_transcripts(self, room, *, closing: bool = False) -> None:
        """Release STT results in commit order, including terminal gaps.

        No floor lock: the floor waits for this producer. Once a deadline
        releases a missing slot, its late result is context for later grants.
        """
        hearing = room.hearing
        async with hearing.release_lock:
            while self.room is room and (closing or not self._closed):
                # Late results for slots already released at the deadline.
                late = next((s for s in range(1, hearing.released + 1)
                             if hearing.commits[s].event is not None
                             and hearing.commits[s].outcome in ("missing", "failed")), None)
                seq = late or hearing.released + 1
                slot = hearing.commits.get(seq)
                if slot is None or (slot.event is None and slot.outcome == "pending"):
                    break
                if late is None:
                    hearing.released = seq
                ev = slot.event
                if ev is not None and ev.get("type") == "user_transcript":
                    slot.outcome = "suppressed"
                    await self._record_user_turn(ev["text"], **_turn_meta(ev))
                elif ev is not None:
                    slot.outcome = ("empty" if ev.get("why") == "transcript_empty" else "failed")
                    # A terminal missing event is consumed exactly once.
                    slot.event = None
                # Do not retain transcript metadata's PCM for the room's
                # lifetime. Only accepted text and the terminal verdict last.
                slot.event = None
                self._wake_routing()

    async def _record_user_turn(self, text: str, *, garbled: bool = False,
                                item_id: Optional[str] = None,
                                probe: bool = False, replay: bool = False,
                                voiced_ms: Optional[int] = None,
                                voiced_span_ms: Optional[int] = None,
                                committed_at: Optional[float] = None,
                                spoken_at: Optional[float] = None,
                                pcm: Optional[bytes] = None,
                                check: Optional[dict] = None,
                                confidence: Optional[dict] = None,
                                room_sequence: Optional[int] = None) -> None:
        """Record one participant utterance, once, as said.

        `garbled` is the bridge saying the transcriber dropped part of this
        line (its "{}" placeholder; see voice/realtime.py). A line that was
        NOTHING but placeholders arrives with empty text: the participant
        spoke and none of it was transcribed, which the record says as
        `user_turn_untranscribed` rather than saying nothing at all.

        The rest is the bridge's account of the commit the transcript came
        from (issue #21; see RealtimeVoiceSession._tag_commit): `probe` for a
        silence probe's pad, `replay` for the participant's own line put in
        front of the gateway a second time, `voiced_ms` for how much voice the
        commit held (None where the route cannot say). What is not recorded as
        a turn is written as `user_turn_suppressed` with its text, never
        dropped: the reason says which rule withheld it. `voiced_span_ms` is
        where that voice sat (first voiced frame to last), which the rate gate
        divides by. `committed_at` is when that commit went out, which is how
        a 1:1 reply to it is told from an older one (see _withdraw_reply).
        `spoken_at` is when the participant began saying it (wall clock; see
        _tag_commit), which is where the record and the page put the line.
        `pcm` is the audio the commit held, where the bridge kept it: what a
        line that may be the transcriber's invention is heard again from
        (_speech_check, pipeline 2026-09-30a); `check` the hearing of it that
        _on_participant_commit started as the commit went out. `confidence`
        is the transcriber's own word scores for the line, where the session
        asked for them (voice/transcript_gates.py, pipeline 2026-11-06a).
        """
        def unreliable(reason: str) -> None:
            # For the room: an arrival that will not reach the director.
            # See _unreliable_arrivals and _run_group_turn. Bounded, and kept
            # only where a group turn will take it.
            if hasattr(self, "_unreliable_arrivals") and self.is_group():
                self._unreliable_arrivals.append(
                    {"reason": reason, "text": text, "voiced_ms": voiced_ms,
                     "at": time.time()})
                del self._unreliable_arrivals[:-16]

        def drop_check() -> None:
            # A hearing begun at the commit (_on_participant_commit) that
            # nothing will wait for: a gate below decides without it.
            task = check.get("task") if isinstance(check, dict) else None
            if task is not None and not task.done():
                task.cancel()

        def suppressed(reason: str, **extra) -> None:
            observe(self, "decision", item_id, "duplicate" if reason == "replay_duplicate" else "suppressed", reason)
            drop_check()
            self.session.store.event(
                "user_turn_suppressed", reason=reason, text=text,
                garbled=garbled, item_id=item_id, voiced_ms=voiced_ms,
                channel="voice", segment=getattr(self, "segment", None),
                **extra,
            )
            if reason != "replay_duplicate":
                # A replay's duplicate is a copy of a line that was already
                # routed; every other suppression is a line nobody said.
                unreliable(reason)

        if probe:
            observe(self, "decision", item_id, "suppressed", "probe_pad")
            # The transcript of the watchdog's own pad (issue #21: "Thank you
            # very much." in S2A, which steering then read as the participant
            # being condescending). Nobody spoke; it is no participant's
            # transcript and does not count as one arriving.
            if text or garbled:
                suppressed("probe_pad")
            drop_check()
            return
        arrived = getattr(self, "_transcripts_arrived", 0)
        marker = getattr(self, "_replay_marker", None)
        if replay:
            # One replay transcript per replay; the marker is spent either way.
            self._replay_marker = None
        if replay and marker is not None and arrived > marker:
            # The line was replayed because no transcript had come back for
            # it, and then the original's did after all: this is the same
            # participant turn transcribed a second time (seen twice in the
            # archive, dormant). The first one stands.
            suppressed("replay_duplicate")
            return
        if hasattr(self, "_transcripts_arrived"):
            self._transcripts_arrived = arrived + 1
        # Arrival, not acceptance: a transcript this method goes on to drop
        # as a duplicate or an echo still arrived when it arrived.
        _timer(self).transcript_arrived()
        # Every no_speech suppression below also withdraws the 1:1 reply its
        # commit already started, as the rate gate does (pipeline 2026-09-28a).
        # S2A s_1790278762_09bcbb: a commit at 245.84 s came back "。", was
        # suppressed, and Morgan's reply to it still played 248.1-258.3 s, so
        # the character spoke twice in a row to nobody and the beat that
        # commit fired was spent. Rooms skip the turn in _run_group_turn.
        if _realtime.drop_wordless() and _realtime.is_wordless(text):
            # No letter or digit at all: the transcriber describing a sound,
            # whatever the voiced count (see voice/realtime.drop_wordless).
            suppressed("no_speech")
            await self._withdraw_reply(text, "no_speech", committed_at, voiced_ms)
            return
        if _realtime.drop_annotations() and _realtime.is_annotation_only(text):
            # "(laughter)" / "[background noise]": the transcriber's tags,
            # with letters in them, and nothing outside them. The same rule
            # as the word-less line above, told apart on the record by
            # `annotation_only` (see voice/realtime.drop_annotations).
            suppressed("no_speech", annotation_only=True)
            await self._withdraw_reply(text, "no_speech", committed_at, voiced_ms)
            return
        if (voiced_ms is not None and voiced_ms <= _realtime.drop_voiced_ms()
                and _realtime.is_filler_only(text)):
            # The one hard drop, and deliberately narrow: next to no voice in
            # the commit AND nothing but punctuation or fillers in the text
            # ("." / "Um..." / "Mhm."), i.e. the transcriber describing
            # silence. Anything with a word in it is kept (below), however
            # little voice was under it: a word list of stock phrases would
            # suppress participants who really said "thank you".
            if text or garbled:
                suppressed("no_speech")
                await self._withdraw_reply(text, "no_speech", committed_at,
                                           voiced_ms)
            else:
                observe(self, "decision", item_id, "suppressed", "no_speech")
                unreliable("no_speech")
                drop_check()
            return
        if not text:
            observe(self, "decision", item_id, "missing", "empty_content")
            drop_check()
            if garbled:
                self.session.store.event(
                    "user_turn_untranscribed", channel="voice",
                    segment=self.segment,
                )
            return
        # THE RATE GATE (issues #21, #24; pipeline 2026-09-24a). More words
        # than the voice under them could carry: the transcriber inventing
        # over a near-silent commit. The tester's S3A room recorded "I'm not
        # a cat. I'm a cat. I'm a cat. I'm a cat. I'm a cat." over 340 ms of
        # voice (47 words per voiced second; real lines there ran 1.4-6.1),
        # and the director routed on it. Words anywhere in the line count,
        # fillers included, so this is not a phrase list; a real "Thank you."
        # over 380 ms is 5.3 and kept. Over the voiced SPAN since 24b, which
        # a quieter voice does not shrink the way it shrinks the voiced
        # count. See _realtime.implausible_rate.
        rate = _realtime.implausible_rate(text, voiced_ms, voiced_span_ms)
        if rate is not None:
            suppressed("implausible_rate", words=rate["words"],
                       voiced_span_ms=voiced_span_ms,
                       words_per_voiced_s=rate["words_per_voiced_s"])
            await self._withdraw_reply(text, "implausible_rate",
                                       committed_at, voiced_ms)
            return
        # THE CONFIDENCE GATE (pipeline 2026-11-06a; gpt route). The
        # transcriber's own word scores say it was guessing: over room tone
        # and silence it wrote "Sure." at -3.5 and "Yes." at -3.6 a word,
        # where every real short line scored better than -0.3. A verdict,
        # not a drop: an unsure line still goes to the speech check it was
        # selected for (a confident four-token name sums to about -2.2, and
        # the hearing is what rescues it), and is suppressed below only when
        # that check hears nothing or there is no check for it. Echo of a
        # character is confident and passes; that is the check's to catch.
        # Inert on the cascade route, which sends no logprobs. See
        # voice/transcript_gates.py.
        unsure = _gates.unsure(confidence)
        # THE SPEECH CHECK (pipeline 2026-09-30a; gpt route). A short line, a
        # line in another script, or a line begun over a character's
        # playback is heard again from its own audio before anything reads
        # it. Nobody speaking in it: no_speech, like the gates above, and the
        # reply its commit started is withdrawn. Anything else is written as
        # below, with the live text, except a line in another script that the
        # check heard in English.
        # Called through the class: the record's test doubles borrow this
        # method without inheriting the rest. What the line arrived into is
        # taken first: the check can outlast it (S1's hand-off, an advance, a
        # room closing), and a line said to one conversation must not open,
        # route in, or withdraw a reply from the next one.
        arrived = time.time()
        context = RealtimeVoiceSessionRunner._conversation_context(self)
        checked = await RealtimeVoiceSessionRunner._speech_check(
            self, text, pcm=pcm, check=check, spoken_at=spoken_at,
            item_id=item_id, voiced_ms=voiced_ms)
        moved = (checked is not None and
                 RealtimeVoiceSessionRunner._conversation_context(self) != context)
        if checked is not None:
            if checked["outcome"] == "no_speech":
                suppressed("no_speech", speech_check=checked["reason"],
                           **({"after_switch": True} if moved else {}))
                if not moved:
                    await self._withdraw_reply(text, "no_speech", committed_at,
                                               voiced_ms)
                return
            heard = checked.get("text")
            if (checked["outcome"] == "heard" and checked["reason"] == "non_latin"
                    and heard and not _speech_check.non_latin(heard)):
                checked["original"] = text
                text = heard
        outcome = checked.get("outcome") if checked is not None else None
        heard = (checked.get("text") or "").strip() if checked is not None else ""
        # The confidence gate's verdict, now that the check has had its say:
        # words heard keep the line (flagged below); nothing heard, a check
        # that could not decide, or no check at all (another route, a line
        # the check does not select) and the transcriber's own doubt stands.
        if unsure and not (outcome == "heard" and heard):
            suppressed("low_transcriber_confidence", **confidence,
                       **({"speech_check": outcome} if outcome else {}),
                       **({"after_switch": True} if moved else {}))
            if not moved:
                await self._withdraw_reply(text, "low_transcriber_confidence",
                                           committed_at, voiced_ms)
            return
        # THE ENGLISH GATE (pipeline 2026-11-06a; every route). A short line
        # with not one English word in it, after the check above has had its
        # say: "Tuurlijk." (Latin script, so the check keeps the live text
        # whatever it heard), or a line in another script the check could not
        # put into English. Where the check heard English in the same audio,
        # that is the line. Where it heard DIFFERENT words and none of them
        # is English either, or heard nothing at all, nobody here said it.
        # Where it heard the same word back ("Priyanka."), two models agree
        # it was said and the list is what is short, so the line stays,
        # flagged. Where NO check ran (the cascade route, production) or it
        # could not decide (timeout, error, no audio), the line is kept and
        # flagged too: a word list alone does not silence anybody's
        # "Gotcha." See voice/transcript_gates.py.
        names = RealtimeVoiceSessionRunner._gate_names(self)
        foreign = _gates.not_english(text, names)
        language_unknown = None
        if foreign is not None:
            same = heard and _norm_speech(heard) == _norm_speech(text)
            if outcome == "heard" and heard and _gates.not_english(heard, names) is None:
                checked.setdefault("original", text)
                text = heard
            elif (outcome == "heard" and heard and not same) or outcome == "empty":
                suppressed("not_english", unknown=foreign["unknown"],
                           speech_check=outcome,
                           **({"after_switch": True} if moved else {}))
                if not moved:
                    await self._withdraw_reply(text, "not_english",
                                               committed_at, voiced_ms)
                return
            else:
                language_unknown = foreign["unknown"]
        # The line's arrival, not the check's end, is what the duplicate and
        # echo windows below measure: they are about when it came.
        now = arrived
        norm = _norm_speech(text)
        # The bridge can deliver the same utterance twice (append + commit)
        # within moments; record it once. Keep the window tight (the
        # double-delivery timescale) so a participant who genuinely repeats
        # themselves seconds later is not silently dropped.
        if norm and norm == self._last_user_norm and now - self._last_user_at < 2:
            # Written down rather than dropped without a trace (pipeline
            # 2026-09-23c): the rule is right, and the record should say it ran.
            observe(self, "decision", item_id, "duplicate", "exact")
            self.session.store.event("user_transcript_duplicate_dropped",
                                     text=text, matched=self._last_user_text,
                                     exact=True)
            return
        # Echo guard: an agent's line played over speakers can come back
        # transcribed as participant speech (Chrome's AEC does not cancel
        # WebAudio playback). Real playback echo arrives inside one buffer, not
        # five turns later, so only lines that finished moments ago are
        # candidates; the unbounded last-six list let a character's line from a
        # minute earlier delete a participant turn that happened to resemble it.
        echo_of = None
        for at, aid, atext in self._recent_agent_texts:
            if now - at > ECHO_WINDOW_SECONDS:
                continue
            if _is_echo(norm, _norm_speech(atext)):
                echo_of = aid
                break
        if echo_of is not None:
            # Suspected, and recorded as such — but NOT as a `user_turn`.
            #
            # A previous revision wrote both events, reasoning that a dropped
            # turn and a turn that never happened are indistinguishable
            # afterwards. The audit trail half of that is right and is kept:
            # `echo_dropped` carries the verbatim text and the character it
            # matched, events.jsonl is append-only, and the participant's own
            # microphone channel is in user_audio.wav, so a retranscribe pass or
            # a human can still adjudicate every one of these.
            #
            # The `user_turn` half was not right. `echo_suspected`/`echo_of` do
            # not survive contact with anything downstream: encounter_record
            # copies only t/role/text into the transcript, so by the time a
            # record exists the flag is gone and the line reads as
            # `role=participant`. rater_packet then shows the AI character's own
            # sentence to a human rater as something the participant said,
            # an offline judge would give it a U-index, and
            # app._count_user_turns counts it towards the encounter being
            # non-empty. A turn withheld here is a gap that names itself; an
            # echo written as participant speech is a fabricated turn that
            # nothing downstream can detect. Between a recorded gap and a silent
            # fabrication this study takes the gap.
            #
            # See needs_elsewhere: if these are ever to reach a rater, the flag
            # has to be carried through encounter_record and rendered as a note.
            observe(self, "decision", item_id, "echo", "character_playback")
            self.session.store.event(
                "echo_dropped", matches=echo_of, text=text,
                channel="voice", script_mismatch=_script_mismatch(text),
            )
            return
        # Several sessions can transcribe the same utterance with slightly
        # different wording (the scribe plus a member on a route where
        # colleagues arrive as text, so the member hears only the participant):
        # within a short window, a near-match is the same turn. origin/main's
        # rule, kept whole — 60% of the shorter line's words, 5 s.
        #
        # TWO things about where it sits, both fixed on 2026-09-15.
        #
        # It is AFTER the echo guard now, not before. A line that is both an
        # echo of a character and a near-match of the last participant turn is
        # an echo: `echo_dropped` names the character it matched and is what a
        # retranscribe pass adjudicates, while `user_transcript_duplicate_dropped`
        # says only "we have seen this". Running the looser test first relabelled
        # the more specific finding as the vaguer one.
        #
        # And it only runs where a second transcriber EXISTS. It ran on every
        # family, and on plain flash — the route every measurement in this file
        # was taken on — _pump_member throws its members' user transcripts away,
        # so the scribe is the only channel and nothing can produce a duplicate.
        # All the rule could do there was delete real speech: probed live,
        # "yes" then "yes exactly" 0.2 s later, and "I think the deadline
        # slipped" then "...slipped a lot", were both dropped on plain flash.
        # A participant who builds on their own sentence does exactly that.
        #
        # Third fix, 2026-09-23 (issue #24): 60% of the shorter line was far
        # too loose. "I have a feeling that we're not on the same page right
        # now." shared exactly 3 of the 5 words of "Okay, I think we have..."
        # said 3.4 s earlier, and the participant's clearest attempt to join
        # the S4A room was deleted. Two transcribers of ONE utterance agree
        # on nearly every word, so the bar is now containment or close to it
        # (PARTICIPANT_DEDUPE_OVERLAP, default 0.9), on words that keep their
        # apostrophes ("we're" is one word, not "we" + "re").
        if self._second_transcript_source() and norm and self._last_user_norm \
                and now - self._last_user_at < 5:
            def words(line: str) -> set:
                return set(_WORD_CHARS.findall(
                    (line or "").lower().replace("\u2019", "'")))
            a, b = words(text), words(self._last_user_text)
            if a and b:
                overlap = len(a & b) / min(len(a), len(b))
                if overlap >= _realtime.dedupe_overlap():
                    observe(self, "decision", item_id, "duplicate", "overlap")
                    self.session.store.event(
                        "user_transcript_duplicate_dropped", text=text,
                        matched=self._last_user_text, overlap=round(overlap, 3))
                    return
        # Short-voiced: kept, captioned and recorded, but flagged, and held
        # back from the two consumers that read the participant's words as a
        # judgement about them (the steering review and the director), unless
        # it names somebody in the scene, which is routing information however
        # short the line. See _realtime.min_voiced_ms.
        low_confidence = (voiced_ms is not None
                          and voiced_ms < _realtime.min_voiced_ms())
        named = self._named_in(text) if low_confidence else None
        # Whether the room director reads it (PARTICIPANT_LOW_CONFIDENCE_
        # DIRECTOR): every sure turn, a short one that names somebody, and
        # every short one when the knob says "all".
        to_director = (not low_confidence or named is not None
                       or _realtime.low_confidence_director() == "all")
        self._last_user_norm, self._last_user_at = norm, now
        self._last_user_text = text
        self._last_user_low_confidence = low_confidence
        self._user_utterances += 1
        # A low_confidence line is recorded, captioned and routed as before
        # 24a. 24a also made it skip a room turn when it named nobody, which
        # left a real short answer ("Yes.", "Two.", "Thank you.", or "Casey?"
        # transcribed "TC?") unanswered, with no probe unless an on_silence
        # beat was next (P6 review). The phantoms that rule was aimed at are
        # the rate gate's; this one is the director's to route on context.
        if low_confidence:
            # `to_director` only where the knob overrides the default rule,
            # so a session double without the keyword still takes the rest.
            self.session.append_user(
                text, low_confidence=True, names_cast=named is not None,
                **({"to_director": True}
                   if to_director and named is None else {}))
        else:
            self.session.append_user(text)
        unrouted = getattr(self, "_unrouted_user_texts", None)
        hearing = getattr(getattr(self, "room", None), "hearing", None)
        slot = hearing.commits.get(room_sequence) if hearing is not None else None
        # A late line after the first grant is context, never another route.
        route_line = slot is None or not slot.turn.granted
        if unrouted is not None and to_director and not moved and route_line:
            unrouted.append(text)
            self._last_unrouted_at = now
            RealtimeVoiceSessionRunner._wake_routing(self)
        heard_seq = None
        if not moved:
            # The room's conversation, as a member rebuilt later is given it
            # (pipeline 2026-10-14a).
            heard_seq = RealtimeVoiceSessionRunner._note_room_user_line(
                self, text, spoken_at, room_sequence=room_sequence,
                to_director=to_director)
        unclear = _script_mismatch(text)
        # When they began saying it, on the events' own clock (issue #50).
        # `t` is when the transcript arrived, which is often after a
        # character's line that began while they were still talking, so
        # ordering by `t` put their line under one they had not heard yet.
        # encounter_record orders by this; None where the bridge could not
        # date the line, and such a line keeps its `t` place.
        started = getattr(self.session.store, "started_at", None)
        said_at = (round(spoken_at - started, 3)
                   if isinstance(spoken_at, (int, float))
                   and isinstance(started, (int, float)) else None)
        observe(self, "decision", item_id, "accepted")
        self.session.store.event(
            "user_turn", text=text, channel="voice", script_mismatch=unclear,
            utterance=self._user_utterances, garbled=garbled,
            item_id=item_id, voiced_ms=voiced_ms,
            voiced_span_ms=voiced_span_ms,
            low_confidence=low_confidence, replay=replay,
            spoken_at=said_at,
            # The transcriber's word scores, where it gave them: what the
            # confidence gate's bar is re-read from (pipeline 2026-11-06a);
            # `transcriber_unsure` where they were under it and the speech
            # check heard words anyway, `language_unknown` where the English
            # gate found no English and nothing could hear the line again.
            **({"transcriber_confidence": confidence} if confidence else {}),
            **({"transcriber_unsure": True} if unsure else {}),
            **({"language_unknown": language_unknown} if language_unknown else {}),
            # Where the speech check heard it again: its outcome, and the
            # transcriber's own text where the line is the English it heard.
            **({"speech_check": checked["outcome"],
                **({"transcript_original": checked["original"]}
                   if checked.get("original") else {}),
                # Said to the conversation before this one, and written after
                # it ended: not captioned, routed or counted as its opening.
                **({"after_switch": True} if moved else {})}
               if checked is not None else {}),
        )
        if moved:
            await self.session.broadcast(
                {"type": "transcript", "role": "user", "text": text})
            return
        if hearing is not None and hearing.closing:
            return
        # The research record keeps the raw text (retranscribe repairs it
        # offline); the participant only sees a neutral caption, since a line
        # of foreign script reads as "the app is broken". `utterance` numbers
        # the line, so a page that consolidates captions can tell a second
        # utterance from the continuation of one. `spoken_ago_s` is how long
        # before this frame they began it, so the page can date the line on
        # its own audio clock and put it above a character line that began
        # after it (issue #50).
        utterance = self._user_utterances
        opened_fields = (self._prepare_participant_opened()
                         if hearing is not None else None)

        async def publish():
            await self._send({
                "type": "user_transcript", "text": text, "final": True, "unclear": unclear,
                "utterance": utterance, "garbled": garbled,
                **({"spoken_ago_s": round(max(0.0, time.time() - spoken_at), 3)}
                   if said_at is not None else {}),
            })
            await self.session.broadcast(
                {"type": "transcript", "role": "user", "text": text}
            )
            # An accepted line: the first of a conversation lets the characters
            # answer (pipeline 2026-09-28b).
            if hearing is not None:
                await self._note_participant_opened(fields=opened_fields)
            else:
                await self._note_participant_opened()
            # A room member rebuilt while this was being said missed its audio
            # (pipeline 2026-10-14a).
            await RealtimeVoiceSessionRunner._tell_late_line(
                self, text, spoken_at, heard_seq)

        if hearing is not None:
            hearing.spawn(publish())
        else:
            await publish()

    # ── the speech check (pipeline 2026-09-30a; gpt route) ─────────────────
    #
    # On a real microphone the gpt route's transcriber writes words over noise
    # and over the characters' own voices from the participant's speakers
    # (S4A s_1790781273_b8b7cc: "Democrat", "Tuurlijk.", "Sexuality", "Hi."),
    # and the room routed on them. So a line that looks like one of those is
    # heard again from its own commit's audio (server/speech_check.py) before
    # it is written, captioned or routed on. It is awaited where it arrives,
    # so the pump that delivered it waits too: a 1:1 reply to the line is not
    # relayed until the line is decided (and is withdrawn with it when nobody
    # said it), and the scribe's next transcript is written after it, in
    # order. A room's routing waits on _speech_checks_pending as it waits on
    # a transcript the scribe still owes (_run_group_turn,
    # _await_followup_gap). Bounded by SPEECH_CHECK_TIMEOUT_S; a check that
    # fails or runs out keeps the line as it came.

    def _speech_check_active(self) -> bool:
        """True where this encounter's participant lines go through the
        speech check: a family row that asks for it (gpt) and SPEECH_CHECK
        not turned off."""
        room = getattr(self, "room", None)
        model = (getattr(room, "model", None)
                 or getattr(getattr(self, "rt", None), "model", None)
                 or realtime_model())
        return _realtime.speech_check_family(model) and _speech_check.enabled()

    def _said_over_playback(self, spoken_at: Optional[float]) -> bool:
        """Whether a line begun at `spoken_at` (wall clock) began while the
        page was playing a character, or within SPEECH_CHECK_PLAYBACK_TAIL_S
        of that stopping (_play_spans: every relayed chunk, joined, and cut
        where a barge-in cut it)."""
        if not isinstance(spoken_at, (int, float)):
            return False
        tail = _speech_check.playback_tail_s()
        return any(start <= spoken_at <= end + tail
                   for start, end in (getattr(self, "_play_spans", None) or []))

    def _conversation_context(self) -> tuple:
        """Which conversation a participant line lands in: the segment, the
        1:1 character, the room and the series position (not the socket: a
        reconnect is the same conversation). Compared across the speech
        check's wait (_record_user_turn)."""
        return (getattr(self, "segment", None), getattr(self, "agent_id", None),
                id(getattr(self, "room", None)), getattr(self, "_series_idx", None))

    def _speech_check_names(self) -> List[str]:
        return [a.name for a in (getattr(self, "cast", None) or [])
                if getattr(a, "name", None)]

    def _gate_names(self) -> List[str]:
        """What the English gate accepts as a name: the cast's names, and
        every capitalised word of the scenario's own text (intro, scene,
        briefs, director prompt), so someone a brief mentions but who is not
        in the room ("Priya" in S3A) is not a foreign word. Computed once per
        runner; the scenario does not change under it."""
        cached = getattr(self, "_gate_names_cache", None)
        if cached is not None:
            return cached
        names = list(RealtimeVoiceSessionRunner._speech_check_names(self))
        scenario = getattr(getattr(self, "session", None), "scenario", None)
        if scenario is not None:
            texts = [v for v in vars(scenario).values() if isinstance(v, str)]
            for a in getattr(scenario, "cast", None) or []:
                texts += [v for v in vars(a).values() if isinstance(v, str)]
            names += sorted(_gates.names_in(" ".join(texts)))
        try:
            self._gate_names_cache = names
        except AttributeError:  # a test double without __dict__
            pass
        return names

    def _on_participant_commit(self, tag: dict) -> None:
        """The bridge's on_commit: a participant commit has just gone out.
        Start hearing it again now (SPEECH_CHECK_AT_COMMIT), while its
        transcript is still being made, so a line that turns out to need the
        check waits for what is left of it rather than for all of it. A line
        that does not is cancelled when its transcript arrives
        (_speech_check). Where the check is off there is nothing to start."""
        hearing = getattr(getattr(self, "room", None), "hearing", None)
        if hearing is not None and not tag.get("probe") and not tag.get("replay"):
            tag["room_sequence"] = hearing.commit(scribe=self.room.scribe)
        if (not tag.get("pcm") or tag.get("probe") or not _speech_check.at_commit()
                or not RealtimeVoiceSessionRunner._speech_check_active(self)):
            return
        tag["check"] = {
            "task": asyncio.ensure_future(_speech_check.hear(
                tag["pcm"], names=RealtimeVoiceSessionRunner._speech_check_names(self))),
            "started": time.time()}

    async def _speech_check(self, text: str, *, pcm: Optional[bytes],
                            spoken_at: Optional[float], item_id: Optional[str],
                            voiced_ms: Optional[int],
                            check: Optional[dict] = None) -> Optional[dict]:
        """Hear a line that may be the transcriber's invention again, from
        its commit's audio: the hearing `check` started at the commit where
        there is one (_on_participant_commit), else one started now. None when
        the line is not checked (another route, the knob off, no audio kept,
        or nothing about it to check), and a hearing started for it is
        cancelled; otherwise speech_check.hear's result with the `reason` it
        was checked for, written as a `speech_check` event."""
        early = check.get("task") if isinstance(check, dict) else None
        if early is not None and early.cancelled():
            early = None

        def drop() -> None:
            if early is not None and not early.done():
                early.cancel()

        if not pcm or not RealtimeVoiceSessionRunner._speech_check_active(self):
            drop()
            return None
        playing = RealtimeVoiceSessionRunner._said_over_playback(self, spoken_at)
        reason = _speech_check.check_reason(text, during_playback=playing)
        if reason is None:
            drop()
            return None
        started = time.time()
        self._speech_checks_pending = getattr(self, "_speech_checks_pending", 0) + 1
        self._speech_checking_text = text
        try:
            if early is not None:
                # Shielded: the pump that awaits it can be cancelled (an
                # interaction switch, teardown) without cancelling the task
                # under it, which is bounded on its own.
                result = await asyncio.shield(early)
            else:
                result = await _speech_check.hear(
                    pcm, names=RealtimeVoiceSessionRunner._speech_check_names(self))
        except asyncio.CancelledError:
            # The pump that delivered the line is being stopped (a room
            # closing, teardown). The line goes no further, and the record
            # says so with its words, rather than losing them.
            self.session.store.event(
                "speech_check", text=text, reason=reason, outcome="cancelled",
                held_ms=int(round((time.time() - started) * 1000)),
                item_id=item_id, voiced_ms=voiced_ms,
                segment=getattr(self, "segment", None))
            raise
        finally:
            self._speech_checks_pending -= 1
            self._speech_checking_text = None
            RealtimeVoiceSessionRunner._wake_routing(self)
        result = {**result, "reason": reason}
        self.session.store.event(
            "speech_check", text=text, reason=reason,
            outcome=result.get("outcome"), heard=result.get("text"),
            model=result.get("model"), check_ms=result.get("ms"),
            # From the transcript's arrival to the decision: what the
            # caption, the record, a 1:1 reply and a room's routing waited.
            held_ms=int(round((time.time() - started) * 1000)),
            # Whether it was begun at the commit, and how long before the
            # transcript arrived it was.
            at_commit=early is not None,
            head_start_ms=(int(round((started - check["started"]) * 1000))
                           if early is not None else None),
            audio_ms=result.get("audio_ms"), during_playback=playing,
            item_id=item_id, voiced_ms=voiced_ms,
            segment=getattr(self, "segment", None),
            **({"error": result["error"]} if result.get("error") else {}))
        return result

    async def _withdraw_reply(self, text: str, reason: str,
                              committed_at: Optional[float],
                              voiced_ms: Optional[int]) -> None:
        """1:1: the reply to a participant turn a gate has just suppressed.

        On the gpt route the commit itself started that reply, and the
        transcript that shows the turn was invented arrives 0.6-1.6 s after
        the commit, usually before the reply's first audio (median 3.5 s in
        the P5 sims). A reply that has played nothing yet is cancelled
        through the bridge's cancel path, its tail dropped as
        cancelled_output, and written as suppressed_turn_reply_cancelled with
        whatever text it had generated; the participant is left with the
        silence they actually produced, which the watchdog treats as it
        would any other silence (a probe only where the next beat has an
        on_silence line, or the S1 hand-off). One that has already played
        audio is left alone, because cutting it off mid-word would be a
        second fault, and written as reply_to_suppressed_turn.

        Two guards from the P6 review. A reply in flight is only this turn's
        if no commit has gone out since this turn's own (`committed_at`
        against the bridge's last_commit_at): a transcript that comes back
        late, after the participant's next real turn or a probe, must not
        cancel the reply to THAT, so the reply is kept and written as
        reply_to_suppressed_turn with kept="later_commit". And a planted beat
        the cancelled reply was briefed to perform is taken back
        (_retract_withdrawn_beat): the turn end fired it, and the next turn's
        brief would otherwise move on to the beat after it, leaving this one
        counted as reached and never spoken. A hand-off note (no trigger) is
        left pending: the brief is a persistent session.update and the next
        reply speaks it. Rooms do this in _run_group_turn instead, before
        any reply is asked for.

        And one from issue #321 (pipeline 2026-11-27b). A closing line the
        watchdog has asked for is not a reply to this turn at all: the
        proactive hand-off asked for it because the participant had been
        quiet past the timebox, and its probe keeps the buffer, committing it
        as their turn, whenever the room put more than drop_voiced_ms of
        noise in it. That commit comes back "[no speech]", and withdrawing
        the reply withdrew the closing line with nothing left to ask for it
        again (_handoff_probed is spent), so the character stayed until the
        participant spoke (S1A s_1795557356_2bfea9: asked for at 60.1 s,
        withdrawn, spoken at 82 s; the hand-off at 87.6 s). It is kept and
        written as reply_to_suppressed_turn with kept="handoff". A closing
        line that is briefed but not yet asked for is withdrawn as before:
        the watchdog asks for it once they have been quiet HANDOFF_IDLE_S."""
        if self.room is not None or self.is_group():
            return
        rt = self.rt
        if rt is None:
            return
        fields = dict(agent_id=self.agent_id, segment=self.segment,
                      interaction=self._interaction_id(), reason=reason,
                      text=text, voiced_ms=voiced_ms)
        audio_ms = turn_audio.audio_ms(self._turn_audio_bytes) if self._speaking else 0
        in_flight = bool(getattr(rt, "responding", False)
                         or getattr(rt, "autofire_active", False))
        began = getattr(self, "_agent_turn_began_at", 0.0) or 0.0
        answered = committed_at is not None and began >= committed_at
        if audio_ms > 0 or (not self._speaking and not in_flight and answered):
            self.session.store.event(
                "reply_to_suppressed_turn", audio_ms=audio_ms or None,
                playing=bool(self._speaking), **fields)
            return
        if not (self._speaking or in_flight):
            # Nothing is answering it (a commit that returned early); there
            # is nothing to withdraw.
            return
        latest = getattr(rt, "last_commit_at", None)
        if (committed_at is not None and isinstance(latest, (int, float))
                and latest > committed_at):
            # What is in flight answers a later commit (see the docstring).
            self.session.store.event(
                "reply_to_suppressed_turn", audio_ms=None, playing=False,
                kept="later_commit", **fields)
            return
        note = self._pending_direction or {}
        if (self._handoff_probed and note.get("source") == "handoff"
                and note.get("interaction") == self._interaction_id()):
            # The closing line, which the watchdog asked for (see the
            # docstring): it is spoken, and its turn moves the encounter on.
            self.session.store.event(
                "reply_to_suppressed_turn", audio_ms=None, playing=False,
                kept="handoff", **fields)
            return
        if committed_at is not None and (
                rt is self._unheard_drop_rt
                or committed_at == self._unheard_drop_commit_at):
            # The sound that dropped an unheard reply (#322) was not a turn:
            # this reply is the one that answers the line still owed.
            # `_unheard_drop_rt` is still set when its transcript gets here
            # before the commit that asked for the reply has returned.
            self.session.store.event(
                "reply_to_suppressed_turn", audio_ms=None, playing=False,
                kept="dropped_line", **fields)
            return
        cancel = getattr(rt, "cancel_unheard_reply", None)
        rid = await cancel() if cancel is not None else None
        if rid is None:
            # A route whose cancel is inert (Gemini): the reply will play.
            self.session.store.event(
                "reply_to_suppressed_turn", audio_ms=None, playing=False,
                cancel="not_on_this_route", **fields)
            return
        self._barged_response_id = rid or None
        generated = ""
        if self._speaking:
            # A turn the reply's first transcript delta opened, with no audio
            # behind it. It is not written as an assistant_turn (nothing of it
            # was heard); its text is on the event instead, and the page is
            # told to drop the caption it had started.
            generated = "".join(self._agent_text).strip()
            self._agent_text = []
            self._turn_audio_bytes = 0
            self._speaking = False
            await self._send({"type": "assistant_interrupted"})
        pending = self._pending_direction or {}
        self.session.store.event(
            "suppressed_turn_reply_cancelled", response_id=rid or None,
            generated_text=generated or None,
            pending_trigger_id=pending.get("trigger_id"), **fields)
        self._retract_withdrawn_beat()

    def _retract_withdrawn_beat(self, reason: str = "reply_withdrawn") -> None:
        """Take back the planted beat a withdrawn 1:1 reply was to perform.

        The same discipline _probe_room applies to a grant that failed. The
        trigger_fired row stays (the log is append-only); trigger_undelivered
        with the same `index` cancels it for anything that counts coverage
        (verify_record's _trigger_ledger), the beat index and _fired go back,
        and the direction is cleared, so the next turn's brief fires the SAME
        beat again and the reply to that performs it. Where it cannot safely
        be put back (a brief is being issued this moment, or the beat is no
        longer the last one spent) it is written stage_direction_unperformed
        instead, which the ledger nets the same way, and not offered again.
        Synchronous, so nothing can interleave between the read and the
        write; never under _brief_lock, whose holder may be waiting on an ack
        that only the pump calling this can read."""
        pending = self._pending_direction or {}
        tid = pending.get("trigger_id")
        if (not tid or pending.get("agent_id") not in (None, self.agent_id)
                or pending.get("interaction") != self._interaction_id()):
            return
        idx = self._trigger_idx - 1
        triggers = self._triggers()
        common = dict(trigger_id=tid, interaction=self._interaction_id(),
                      segment=self.segment, agent_id=self.agent_id,
                      reason=reason)
        if (not self._brief_lock.locked() and 0 <= idx < len(triggers)
                and triggers[idx].get("id") == tid
                and self._fired and self._fired[-1] == tid):
            self.session.store.event(
                "trigger_undelivered", index=idx,
                probing=bool(pending.get("probing")), **common)
            self._trigger_idx = idx
            self._fired.pop()
        else:
            self.session.store.event("stage_direction_unperformed", **common)
        self._pending_direction = None

    def _note_commit_reply(self) -> None:
        """A 1:1 reply to what the participant just said is now in flight."""
        self._participant_commit_at = time.time()
        self._commit_reply_rt = self.rt
        if self._unheard_drop_rt is self.rt:
            self._unheard_drop_commit_at = getattr(self.rt, "last_commit_at",
                                                   None)
        self._unheard_drop_rt = None

    def _reply_unheard(self) -> bool:
        """1:1 (#322): the reply to the participant's last commit is still in
        flight and none of its audio has been sent to the page. Not
        `_speaking`: it is up from the reply's first text, and is not up at
        all before that. `_turn_audio_heard` is read only while `_speaking`,
        so an earlier turn's audio cannot count as this one's; a retry keeps
        it, because the page has heard the head. False on a route whose cancel
        is inert (Gemini)."""
        rt = self.rt
        if (self.room is not None or self.is_group() or rt is None
                or rt is not self._commit_reply_rt
                or not getattr(rt, "discards_cancelled_output", False)):
            return False
        if self._speaking:
            return not self._turn_audio_heard
        return bool(getattr(rt, "responding", False)
                    or getattr(rt, "autofire_active", False))

    async def _drop_unheard_reply(self) -> None:
        """The participant paused, their turn was committed, and they were
        only drawing breath: they are talking again before any of the reply
        has played. Kept, it starts over them once it arrives (#322). Nobody
        has heard any of it, so it is cancelled, it is not written as a turn,
        and its planted beat is given back; what they say now is committed
        and answered together with the first part."""
        rt = self.rt
        announced = self._speaking
        response_id = getattr(rt, "_response_created_id", None)
        self._barged_response_id = response_id
        generated = ""
        if announced:
            generated = "".join(self._agent_text).strip()
            self._agent_text = []
            self._turn_audio_bytes = 0
            self._speaking = False
        elif self._settling_late_from is not None:
            # This reply's first words, parked on the turn still settling.
            generated = "".join(self._end_settling()).strip()
        self._commit_reply_rt = None
        self._unheard_drop_rt = rt
        self._handoff_reply_in_flight = False
        await rt.cancel_unheard_reply()
        self.session.store.event(
            "split_turn_dropped_unheard", agent_id=self.agent_id,
            segment=self.segment, interaction=self._interaction_id(),
            since_commit_s=round(
                self._speech_started_at - self._participant_commit_at, 3),
            response_id=response_id, generated_text=generated or None)
        self._retract_withdrawn_beat("reply_unheard_on_resume")
        if announced:
            self._play_cursor = time.time()
            RealtimeVoiceSessionRunner._cut_play_spans(self, self._play_cursor)
            await self._send({"type": "assistant_interrupted"})

    async def _answer_dropped_line(self) -> None:
        """The sound that dropped an unheard reply (#322) was too short to be
        a turn, so no commit will ask for another: ask for it here."""
        rt, self._unheard_drop_rt = self._unheard_drop_rt, None
        if rt is None or rt is not self.rt or self._closed:
            return
        await self._brief_next_beat(probing=False)
        await rt.request_response()
        self._commit_reply_rt = rt

    async def _switch_character(self, agent):
        """Start a fresh realtime session as `agent`, or None if the gateway refused.

        Re-briefing the existing session does not work: the conversation history
        keeps the model anchored to whoever it has been playing, and it will
        answer as that character no matter what the new instructions say, in
        testing, "Sam" opened with "I'm Riley, Sam's not here."

        A new session is also the right model of the scenario. The hallway
        run-in with Sam is a different scene; Sam was not present for the
        conversation with Riley and should not remember it.

        That reasoning covers a change of character or a change of scene ONLY.
        When the same character carries on the same conversation into the next
        interaction (S2's Morgan across "making the case" and "the deflection
        ladder") _enter keeps the live session instead of calling this, because
        the session is the only place the first half of that conversation
        exists — see _continues_scene.

        Returns the connected session, or None when the connect was refused. The
        caller MUST NOT become `agent` on None: the old session is still live and
        still playing the old character, and a runner that had already adopted
        the new identity would record that character's voice into the new
        character's WAV, write their lines as assistant_turn under the new id,
        and pair them with the new character's stage directions — a corrupted
        encounter that looks complete, not a lost one. The instructions and voice
        are built through the _for helpers so nothing has to be mutated on the
        runner before we know the connect succeeded.
        """
        old = self.rt
        self._switching = True
        # A fresh scene: its framing goes into this connect brief on a family
        # that reads no other (see _fold_opening). Before the instructions are
        # built, or the note is not in them.
        self._fold_opening(agent, group=False)
        new_rt = self._new_session(
            instructions=self._instructions_for(agent),
            voice=self._voice_for(agent),
        )
        try:
            await new_rt.connect()
        except Exception as exc:  # noqa: BLE001
            # Connect failed: do NOT adopt a dead session whose _send() silently
            # no-ops (ws is None) — that would wedge the encounter with the agent
            # never replying again. Keep the old session live instead.
            self._switching = False
            await new_rt.close()
            self.session.store.event(
                "voice_error", where="switch_character",
                agent_id=agent.id, message=redact_key(str(exc)),
            )
            await self._encounter_event(
                "voice_error", agent_id=agent.id,
                detail=f"switch_character: {exc}", severity="error",
            )
            return None
        self.session.store.event(
            "realtime_session_switched", agent_id=agent.id, agent_name=agent.name
        )
        if old is not None:
            await old.close()   # ends the old pump; the outer loop picks up the new session
        return new_rt

    async def _enter(self, agent, *, new_interaction: bool) -> bool:
        """Bring the encounter into `agent`'s part of the scenario.

        Returns True once the runner is actually playing `agent`, False when the
        replacement gateway session could not be opened — in which case nothing
        about who the runner is has changed, no segment_start has been emitted,
        and the caller rolls its own advance back.

        The identity is adopted at the END, with a live session already behind
        it. It used to be adopted first, at the top of this method, and never
        undone: a refused connect (a 429, a revoked key, a gateway blip at an
        interaction boundary — the mid-encounter failures that only become
        possible once real credentials exist) left the PREVIOUS character's
        session live and speaking while the runner, the browser and the record
        had all already become the new one. Every remaining turn was then
        written as assistant_turn under the new agent id, its audio appended to
        the new character's WAV, and its line paired with the new character's
        stage directions. A rater scoring "how did the participant handle Sam"
        would be reading Riley's words, with nothing in the transcript, the WAVs
        or the researcher view to say so. That is not a lost encounter but a
        corrupted one that looks complete, which is the one failure this
        instrument cannot absorb — so the rule is now that the runner never
        names a character it does not have on the wire.
        """
        # A new interaction is NOT automatically a new scene. The old rule
        # (`changed = agent.id != self.agent_id or new_interaction`) opened a
        # fresh, memoryless gateway session at every interaction boundary, so
        # S2's Morgan re-greeted the participant at the start of "the
        # deflection ladder" and restarted the ladder at rung 1 having never
        # heard the case they spent interaction 1 making — and no history can
        # be replayed into a fresh session on this bridge (a text conversation
        # item closes the socket, see docs/migration-plan.md).
        new_scene = new_interaction and not self._continues_scene(self._interaction())
        changed = agent.id != self.agent_id or new_scene
        prev_agent, prev_id = self.agent, self.agent_id
        prev_scene_note = self._scene_note
        # A new scene inherits nothing: clear any note left from an earlier
        # boundary before the two continuation branches below decide whether
        # this one deserves a fresh one.
        self._scene_note = ""
        # Nor the last interaction's first-reply framing (_fold_opening), set
        # on every room lead since 28b: a lead that never spoke under it would
        # carry it, and the unnamed turns routed to it (_run_group_turn), into
        # a kept room's next interaction. Sessions built afresh below
        # (_open_room, _switch_character) fold their own.
        prev_opening = (self._opening_note, self._opening_agent)
        self._opening_note, self._opening_agent = "", None
        # Whether the participant is now with somebody they have not been
        # talking to (S1's hand-off, a room of other people or a new scene):
        # that conversation starts with them too (_await_participant). Not a
        # continuation with the same character or room (S2 i1 -> i2, S4's
        # working session then its close): they have spoken there already.
        new_conversation = False
        failure: Optional[BaseException] = None
        # Hold _model_to_client off self.rt for the whole swap: mid-transition
        # it points at a session that has just been closed or is not connected
        # yet, and pumping either raises RuntimeError("connect() first") out of
        # run() and drops the participant.
        self._transitioning = True
        try:
            if self.is_group():
                wanted = [a.id for a in self._resolve_agents()]
                have = [a.id for a in (self.room.agents if self.room else [])]
                if (self.room is not None and not new_scene
                        and set(wanted) == set(have)):
                    # A member being rebuilt (pipeline 2026-10-14a) is waited
                    # for, so a room whose cast carries on can be kept: one
                    # member missing at this check rebuilds the whole room,
                    # with nobody in it who remembers the meeting. Only where
                    # the room could be kept: this can run on the participant's
                    # own move-on, inline on the microphone's loop.
                    await self._await_member_rebuilds(self.room, set(wanted))
                # Same cast carrying on the same scene (S4's working session
                # then its close): keep the room. Rebuilding it would replace
                # Dan, Priya and Chris with people who never attended the
                # session they are being asked to close, so "the pilot framing
                # was Chris's" would have no referent for anyone in the room.
                keep_room = (
                    self.room is not None
                    and not new_scene
                    and set(wanted) == set(have)
                    and all(self.room.session_for(a) is not None for a in wanted)
                )
                if keep_room:
                    # Re-briefing here is not the mid-stream session.update that
                    # mutes a room member: an interaction change happens between
                    # turns, and rebrief() cancels any reply still in flight and
                    # leaves the floor ungranted before the update goes out.
                    self._cancel_group_turns()
                    # A member rebuilt in the last interaction that has not
                    # spoken since is covered from here by the continuation
                    # note below; its reconnect note is not stacked on it.
                    self._member_notes.clear()
                    # Set on the runner, not concatenated here: this rebrief is
                    # not the brief anyone speaks under. _brief_member rebuilds
                    # a member's instructions from _instructions() before the
                    # first reply of the new interaction, and would drop a note
                    # that lived only in this lambda.
                    self._scene_note = self._continuation_note()
                    await self.room.rebrief(
                        instructions_for=lambda a: self._instructions_for(a)
                    )
                    # A reply the re-brief cancelled was never played: it is
                    # not the character's either (memory hygiene, pipeline
                    # 2026-10-01a; one that was played is kept and said so).
                    for aid, crid in dict(getattr(
                            self.room, "last_rebrief_cancelled", None) or {}).items():
                        await _memory_forget(self, aid, crid,
                                             reason="rebrief_cancel",
                                             why="rebrief")
                    # A kept room keeps its sessions, but not necessarily its
                    # relay pumps: a member whose own end_conversation ended its
                    # pump would be mute for the whole of the next interaction
                    # while give_floor still reported success. Re-spawn anyone
                    # whose relay is gone but whose socket is not.
                    self._respawn_member_pumps()
                    self.session.store.event(
                        "group_room_kept", agents=wanted,
                        interaction=self._interaction_id(),
                    )
                else:
                    old = self.rt
                    new_conversation = new_scene or set(wanted) != set(have)
                    await self._open_room()
                    # Close a previous NON-room (1:1) session before adopting a
                    # room member. Otherwise _model_to_client stays blocked
                    # forever in the old session's pump (its async-for never
                    # ends), and the orphaned gateway websocket leaks. Closing
                    # old ends that pump; set _switching first so
                    # _model_to_client resumes its loop into the room-sleep
                    # branch (where per-character _pump_member does the pumping)
                    # instead of exiting entirely.
                    if old is not None and (
                        self.room is None or old not in self.room.sessions.values()
                    ):
                        self._switching = True
                        await old.close()
                # Never fall back to `old` here: it may be the session just
                # closed above, and adopting a dead socket would silence the
                # character for the rest of the interaction. A room with no
                # session for this character is a real failure, so it aborts the
                # boundary rather than being announced and then sat through in
                # silence.
                new_rt = self.room.session_for(agent.id) if self.room else None
                if new_rt is None:
                    raise RuntimeError(f"no room session for {agent.id}")
            elif not (
                # Only a live 1:1 session for this same character in this same
                # scene can be carried over. A room is never carried into a 1:1
                # interaction (_close_room kills every member session), and a
                # session whose socket has already gone has to be rebuilt.
                not changed
                and self.room is None
                and self.rt is not None
                and self.rt.ws is not None
            ):
                new_conversation = changed or self.room is not None
                await self._close_room()
                new_rt = await self._switch_character(agent)
                if new_rt is None:
                    raise RuntimeError(
                        f"gateway refused a session for {agent.id}"
                    )
            else:
                new_rt = self.rt
                new_rt.voice = self._voice_for(agent)
                if new_interaction:
                    # Keep the live session and re-brief it, so the actor still
                    # remembers interaction 1. Safe: an interaction only ends
                    # after the actor's turn is finished (end_conversation, the
                    # pacing gate in _maybe_advance, or the participant choosing
                    # to move on), and cancel_response makes that certain before
                    # the update goes out. This is the same between-turns
                    # update_instructions _steer already performs after every
                    # 1:1 turn. The prohibition on a MID-STREAM re-brief, which
                    # silently mutes this bridge, is unchanged.
                    await new_rt.cancel_response()
                    # Same reason as the group branch above: the note has to
                    # survive the re-brief that carries the participant's next
                    # turn, so it goes on the runner and _instructions() picks
                    # it up until the actor has spoken under it.
                    self._scene_note = self._continuation_note()
                    # Under the brief lock, like every other session.update on
                    # this wire, so a steer landing at the same moment cannot
                    # replace the scene note with an unnoted brief.
                    async with self._brief_lock:
                        acked = await self._deliver_brief(
                            new_rt, self._instructions_for(agent)
                        )
                    # `acked` here is the load-bearing one for a continued
                    # session: this re-brief is what tells the actor it is now
                    # in interaction 2 and must not greet again. Unacknowledged,
                    # the character carries on under interaction 1's brief while
                    # the record has already moved on, which is a segment
                    # boundary the transcript will not agree with.
                    self.session.store.event(
                        "realtime_session_continued",
                        agent_id=agent.id, agent_name=agent.name,
                        interaction=self._interaction_id(), acked=acked,
                    )
            # Everything above worked, so the runner may now BE this character:
            # there is a connected session behind the name. Done inside the try,
            # before the finally clears _transitioning, so _model_to_client can
            # never observe the new identity against the old session.
            self.agent, self.agent_id = agent, agent.id
            self.rt = new_rt
            self.vad.reset()
            self._speaking = False
            self._agent_text = []
            # A line said to the previous character is not replayed to this
            # one.
            self._replay_pcm.clear()
            # The previous character's settling window ends with the character:
            # nothing arriving on the NEW session can belong to a turn the old
            # one was still finishing. The finalize task keeps the list it was
            # handed, so its turn is still written; it just stops being a target.
            self._settling_text = None
            self._settling_late_from = None
            self._settling_stop = None
        except Exception as exc:  # noqa: BLE001, contained below
            failure = exc
        finally:
            self._transitioning = False
        if failure is not None:
            # Nothing above committed the new identity, so the previous
            # character still owns the wire, the record and the UI. Put the
            # scene note back and say plainly what happened: a voice_error
            # naming the interaction that failed to open, and a
            # segment_start_aborted so the record shows an announced boundary
            # that never happened rather than a boundary that silently did.
            self._scene_note = prev_scene_note
            self._opening_note, self._opening_agent = prev_opening
            self.agent, self.agent_id = prev_agent, prev_id
            self.session.store.event(
                "voice_error", where="enter",
                interaction=self._interaction_id(),
                wanted=agent.id, kept=prev_id, message=redact_key(str(failure)),
            )
            await self._encounter_event(
                "voice_error", agent_id=agent.id,
                detail=f"enter: {failure}", severity="error",
            )
            self.session.store.event(
                "segment_start_aborted",
                interaction=self._interaction_id(),
                segment=self.segment, wanted=agent.id, kept=prev_id,
            )
            await self._send({
                "type": "error",
                "message": "The connection to the next part of the "
                           "conversation was lost.",
            })
            if self.room is None and (self.rt is None or self.rt.ws is None):
                # A room was torn down to make way for one that never opened, so
                # there is nothing left that can speak. Ending deliberately puts
                # the failure on the participant's screen and unwinds run(),
                # instead of leaving them talking into a live socket with
                # nobody behind it for the rest of the session.
                self.rt = None
                self._closed = True
            return False
        present = self._resolve_agents()
        if self._interaction_mode() == "one_to_one_series":
            present = [agent]  # a series is one person at a time
        payload = {
            "index": self.segment,
            "interaction": self._interaction_id(),
            "label": self._interaction().get("label", ""),
            "mode": self._interaction_mode(),
            "agent_id": self.agent_id,
            "agent_name": self.agent.name,
            "new_interaction": new_interaction,
            # Who the participant is actually with now, so the UI can show only
            # them, otherwise every character stays on screen and it is unclear
            # who is being spoken to.
            "present": [{"id": a.id, "name": a.name, "role": a.role} for a in present],
            "next": self._next_beat_hint(),
        }
        self.session.store.event("segment_start", **payload)
        await self._send({"type": "segment_start", **payload})
        if new_conversation:
            # Somebody new (S1's hand-off to Sam or Drew, or a room of other
            # people): they wait for the participant too, and the page says so
            # ("You're now with Sam. You start."). A freshly built room used to
            # be opened here by its lead (_open_group_scene, gone in 28b).
            await self._await_participant("handoff")
        return True

    async def run(self) -> None:
        try:
            # Open the gateway sessions INSIDE the try, so a partial group-open
            # failure (one of several connects raises) still reaches the finally
            # that closes whatever did connect, instead of leaking live sockets.
            if self.is_group():
                await self._open_room()
                self.rt = self.room.session_for(self.agent_id) or None
            else:
                # The first interaction's framing, into the one brief the
                # configured family will ever read (see _fold_opening).
                self._fold_opening(self.agent, group=False)
                self.rt = self._new_session(
                    instructions=self._instructions(),
                    voice=self._voice(),
                )
                await self.rt.connect()
            await self._announce_opening()
            # The floor, wrap and stop this runner enforces, and where its
            # clock stands, for the page's ring and End on every link type.
            await self._announce_clock()
            # The participant opens every conversation, 1:1 and rooms alike
            # (pipeline 2026-09-28b): nobody is prompted to speak here, and the
            # page says plainly that they start. After the banner, so they see
            # who they are with first.
            await self._await_participant("start")
            await self._maybe_turn_open()
            # Record what served this encounter, the audit trail has to say
            # which gateway and which models produced the data.
            # The roster this encounter's voices were chosen from, on the
            # record beside the model that dictated it. An analyst asking why
            # two characters sounded alike, or why one never spoke, is asking
            # about the interaction between a scenario's casting and a model's
            # roster, and that is not reconstructable after the fact from the
            # model name alone once the table has moved on.
            self.session.store.event(
                "realtime_session_started", model=self.rt.model,
                voices_offered=realtime_voices(),
                # For the model this session opened, not only the configured
                # one: input rate, transcriber, reply cap and resamplers are
                # per family (see voice.realtime.audio_provenance). `room`:
                # whether this encounter has a room at all, so that
                # room_memory.effective is False on every 1:1 encounter,
                # where nothing of 10-01a runs (see room_memory_provenance).
                **provenance(self.rt.model, room=bool(self._scenario_is_group),
                             **({"room_text_relay": self.room.hearing is not None}
                                if self.room is not None and self.room.caps
                                and self.room.caps.relay_participant_as_text else {}))
            )
            # FIRST_COMPLETED + cancel, not gather: the watchdog loops on
            # _closed and _client_to_model's return paths do not set it, so a
            # plain gather blocks forever once the participant disconnects and
            # this finally would never run. As soon as any coroutine finishes
            # (encounter complete, or the client hung up), mark closed and
            # cancel the rest so cleanup actually happens.
            tasks = [
                asyncio.ensure_future(self._client_to_model()),
                asyncio.ensure_future(self._model_to_client()),
                asyncio.ensure_future(self._silence_watchdog()),
            ]
            done, pending = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED
            )
            self._closed = True
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                if not t.cancelled() and t.exception() is not None:
                    raise t.exception()
        finally:
            self._closed = True
            # Let the turns that are still settling finish writing before the
            # store goes away. A finalize task sleeps out its transcript grace
            # BEFORE it writes steering_pair and assistant_turn, and app.py drops
            # the session the moment run() returns, closing events.jsonl; every
            # event landing after that is discarded in silence. The turn this
            # cost was always the LAST agent turn — the one a rater most needs —
            # and it went missing from the transcript while its audio stayed in
            # the WAV and its stage direction was left paired with nothing. The
            # wait is bounded by the same TRANSCRIPT_GRACE_SECONDS that both
            # finalizers spend, plus a second of slack, so a wedged task cannot
            # hold the socket open.
            #
            # The wait is also the first await in this finally, and a cancelled
            # run() re-delivers CancelledError at it — which skipped
            # _close_room() and rt.close() entirely and leaked every gateway
            # socket the encounter held. Cleanup runs either way now; the
            # cancellation is re-raised afterwards so the caller still sees it.
            cancelled_while_waiting = False
            if self._finalize_tasks:
                grace = float(os.getenv("TRANSCRIPT_GRACE_SECONDS", "3"))
                try:
                    await asyncio.wait(
                        list(self._finalize_tasks), timeout=grace + 1.0
                    )
                except asyncio.CancelledError:
                    cancelled_while_waiting = True
            # Every turn the page never confirmed the end of, written now with
            # what is known; after the finalizes above, so their
            # assistant_done is on it.
            _timer(self).flush()
            # A held call's reply still waiting to be asked for has nobody to
            # ask now (see _reply_after_held_call).
            for task in list(getattr(self, "_held_call_tasks", ()) or ()):
                task.cancel()
            try:
                await self._close_room()
                if self.rt:
                    await self.rt.close()
            finally:
                observe(self, "flush")
            # And the console frames still in flight, for the same reason. They
            # leave as tasks so a researcher's socket can never sit on the
            # participant's audio path — but a task that was only SCHEDULED is
            # not a frame that was sent, and run() returning takes the loop out
            # from under it. The frames spawned last are the burst total and
            # the terminal error that ended the encounter: the two a researcher
            # most needs, silently lost at any console round trip worth the
            # name. Placed after the teardown above, because the room pumps
            # flush their bursts as they are cancelled. Bounded, and by less
            # than the finalize wait, so a console that has stopped reading
            # cannot hold the encounter open either.
            if self._console_tasks:
                try:
                    await asyncio.wait(list(self._console_tasks), timeout=2.0)
                except asyncio.CancelledError:
                    cancelled_while_waiting = True
            if cancelled_while_waiting:
                raise asyncio.CancelledError

    async def _on_turn_ended(self) -> None:
        """_end_participant_turn, marked for the turn cue: while a 1:1 turn
        is being briefed and committed nothing is generating yet, and the
        participant must not be told they can speak in that gap (issue #49)."""
        self._participant_turn_closing = True
        try:
            await self._end_participant_turn()
        finally:
            self._participant_turn_closing = False

    async def _end_participant_turn(self) -> None:
        """The participant's turn is over: route a room, or brief and commit a
        1:1 reply. This is the block that used to sit under `turn_ended` in
        _client_to_model, unchanged; what changed is WHEN it runs on the family
        whose gateway window is longer than the runner's own bar (see
        _end_of_turn_confirm_ms)."""
        self._turn_started_at = time.time()
        if await self._discard_if_too_little_voice():
            # Not a turn: nothing committed, briefed, routed or asked for.
            await self._answer_dropped_line()
            return
        if self.is_group() and self.room is not None:
            # Close the participant's turn on the room's
            # transcription channel FIRST, and await it.
            #
            # The scribe is the only participant channel a room has
            # — _pump_member throws its own user_transcript events
            # away on purpose, because a member's input buffer also
            # carries the other characters' fanned-out audio and the
            # bridge labels all of it "user" — and a buffer is only
            # transcribed when it is committed. give_floor commits
            # the member it is granting and nobody else, so on a
            # family whose own turn detection is switched off
            # (`floor_is_real`; see server/voice/realtime.py's
            # REALTIME_FAMILIES row for gpt-realtime) NOTHING closed
            # the scribe's buffer and the participant was never
            # transcribed at all. Measured on gpt-realtime-2.1
            # against api.ai.it.cornell.edu on a real S4A room, with
            # three synthetic participant utterances: five
            # assistant_turns, 2.18 MB of participant audio in
            # user_audio.wav, and participant_turns = 0 in the
            # record — characters answering somebody who, on paper,
            # said nothing. The participant's speech is the
            # dependent variable, so that encounter cannot be rated.
            #
            # THIS is the moment, and it is the only one the runner
            # has. The room is handed audio and never told when the
            # talking stopped; `turn_ended` is where the runner
            # knows, and it is the same mark that spawns the group
            # turn below. give_floor is the wrong place twice over:
            # it runs after routing, so the transcript would land a
            # turn late, and it does not run at all on a turn the
            # director answers with silence. close_participant_turn
            # is idempotent per turn (it zeroes its own byte counter
            # before committing) and refuses a buffer this room put
            # nothing in, so a doubled or empty commit — a
            # duplicated or fabricated participant turn, which is
            # worse than a missing one — cannot come out of here.
            #
            # Awaited rather than dispatched, because _run_group_turn
            # spends up to ROUTE_TRANSCRIPT_WAIT waiting for exactly
            # this transcript before it routes, and _named_in reads
            # it to see whether the participant addressed somebody
            # by name. One await here and the director routes on the
            # turn it is routing rather than on the previous one.
            #
            # A no-op on the configured Gemini family, by its own
            # first line: that gateway's turn detection closes the
            # participant's buffer itself, so the room commits
            # nothing, pays for nothing, and the path that works
            # today is not touched.
            if await self.room.close_participant_turn():
                _timer(self).commit_sent()
                # What a resumed participant is measured against (see
                # _split_turn_continues).
                self._participant_commit_at = time.time()
            # Tracked (see _spawn_group_turn) so an interaction
            # switch can cancel whichever turn holds self._floor.
            #
            # Not twice for one turn. On the configured family the
            # runner's bar fires inside a lost participant's
            # mid-thought pause and again at the real end; the
            # first spawn is still waiting for the transcript the
            # gateway will only send at the real end, and routes
            # on it. A second routing of the same words is a
            # second speaker granted for one participant turn.
            if self._group_turn_waiting:
                self.session.store.event(
                    "turn_end_withdrawn", agent_id=self.agent_id,
                    segment=self.segment, group=True,
                )
            else:
                self._group_turn_waiting = True
                # What the routing wait counts from (see _run_group_turn):
                # taken now, before the task can queue behind a held floor.
                self._turn_end_arrivals = self._transcripts_arrived
                self._turn_end_speech_began = self._speech_started_at
                self._spawn_group_turn(self._run_group_turn(**(
                    {"text_turn": self.room.hearing.pending_turn}
                    if getattr(self.room, "hearing", None) is not None else {})))
        else:
            # Brief first, then decide whether to commit. The bridge
            # auto-fires a reply after speech + silence, usually
            # within a second of our own turn detection, and
            # committing on top of that yields two replies, both
            # spoken and both transcribed — so the commit is what
            # the wait below guards, and only the commit.
            #
            # An earlier revision waited BEFORE briefing, so that a
            # beat could not be recorded as fired when the reply was
            # already in flight. That was wrong, and measurably so:
            # over five turns of S1A interaction 2 with the bridge
            # auto-firing, it fired 0 of 3 planted beats where the
            # previous behaviour fired 3, and because _maybe_advance
            # returns early while a beat remains it also disarmed
            # the auto-advance for every 1:1 form. update_instructions
            # is a persistent session.update, not a per-response
            # one, so a brief issued during an auto-fired reply is
            # not lost — it governs the NEXT reply. The honest
            # record of that is a beat marked as applying late,
            # which _brief_next_beat writes, rather than no beat at
            # all.
            if self._awaiting_participant and (self.rt.responding
                                               or self.rt.autofire_active):
                # Nothing of theirs is accepted yet, so the reply in flight
                # has not been heard (_hold_first_reply holds it), and it
                # answers only what came before this turn: a line whose
                # transcript is late, or never comes. Left running, it
                # turns the commit below down as "reply in flight" and
                # this turn stays in the buffer with nothing to commit it
                # (before 28b the reply played and the barge-in cancelled
                # it). Cancelled, the reply to this commit answers all of
                # it; its beat is given back so the brief below briefs it
                # again, and what was held of it began before this commit,
                # so it is dropped (pipeline 2026-09-28b).
                if await self.rt.cancel_unheard_reply() is not None:
                    self._retract_withdrawn_beat()
            bind_reply_trace(self, self.rt)
            observe(self, "briefing", "entered")
            try:
                await self._brief_next_beat(probing=False)
            finally:
                observe(self, "briefing", "completed")
            # Per family, not one number. This line read the raw env with a
            # 1.5 s default until 2026-09-15, which was the right bar for the
            # model every 1:1 measurement above was taken on and the wrong one
            # for the model production runs: the native-audio route fires its
            # own reply ~3.3 s after silence (docs/migration-plan.md), so a
            # 1.5 s wait expired ~1.8 s early on EVERY 1:1 turn and the commit
            # below landed on top of a reply that was still coming — the exact
            # double-reply this wait exists to prevent, on S1 and S2, i.e. the
            # whole one-to-one arm. AUTOFIRE_WAIT still overrides, because that
            # env knob is what this default was; see autofire_wait_for_model.
            # The group twin of this wait (_grant) was already family-aware.
            deadline = time.time() + autofire_wait_for_model(self.rt.model)
            while time.time() < deadline and not self.rt.autofire_active:
                await asyncio.sleep(0.05)
            if self.rt.autofire_active:
                self.session.store.event(
                    "autofire_adopted", agent_id=self.agent_id,
                    # The direction just issued reaches the actor one
                    # reply late. Recorded so a rater comparing a
                    # direction to the line it produced can see that
                    # this one governed the following turn.
                    direction_applies_next_turn=bool(self._pending_direction),
                )
                self._note_commit_reply()
            else:
                # Only a commit that went out: commit_turn is a no-op while a
                # reply is in flight, and a stage marked for it matched this
                # turn's transcript to a commit that never happened. (None is
                # a session that does not say; it is taken at its word.)
                if await self.rt.commit_turn() is not False:
                    _timer(self).commit_sent()
                    self._note_commit_reply()

    async def _discard_if_too_little_voice(self) -> bool:
        """THE PRE-COMMIT VOICE FLOOR (issues #21, #24; pipeline 2026-09-24a).

        The runner's VAD ended a participant turn; before anything commits
        it, count the voiced audio the gateway's buffer holds since the last
        commit (the bridge counts it on every append, against the VAD's own
        effective bar). Under PARTICIPANT_COMMIT_MIN_VOICED_MS it is a cough,
        a click or a chair, not a turn: committed, the transcriber would be
        handed near-silence to fill with words. So the buffer is cleared
        (and its restart re-armed, see discard_input), the turn is written as
        participant_turn_discarded with its voiced_ms, and True tells
        _on_turn_ended to do nothing else: no brief, no commit, no reply; in
        a room no scribe commit and no group turn, so _group_turn_waiting and
        the floor are never touched and the silence watchdog carries on as
        if the turn had not been. The audio stays in user_audio.wav.

        Only where the buffer is ours and the voice can be counted (the gpt
        route, 1:1 and the room's scribe); elsewhere the gateway's own turn
        detection commits and this does nothing."""
        floor = _realtime.commit_min_voiced_ms()
        if floor <= 0 or self._closed:
            return False
        room = self.room if self.is_group() else None
        if self.is_group():
            count = getattr(room, "participant_voiced_ms", None)
            channel = "scribe"
        else:
            count = getattr(self.rt, "voiced_since_commit", None)
            channel = "voice"
        voiced = count() if count is not None else None
        if voiced is None or voiced >= floor:
            return False
        try:
            if room is not None:
                gone = await room.discard_participant_turn()
            else:
                gone = await self.rt.discard_input()
        except Exception as exc:  # noqa: BLE001 - commit it as before instead
            self.session.store.event(
                "voice_error", where="discard_participant_turn",
                message=redact_key(str(exc)))
            return False
        gone = gone or {}
        self.session.store.event(
            "participant_turn_discarded", reason="too_little_voice",
            voiced_ms=voiced, min_voiced_ms=floor, channel=channel,
            buffer_ms=gone.get("buffer_ms"), segment=self.segment,
            interaction=self._interaction_id(),
        )
        return True

    # ── participant -> model ───────────────────────────────────────────────
    async def _client_to_model(self) -> None:
        from fastapi import WebSocketDisconnect

        try:
            while not self._closed:
                msg = await self.ws.receive()
                if msg["type"] == "websocket.disconnect":
                    return
                text = msg.get("text")
                if text:
                    await self._handle_client_command(text)
                    continue

                pcm = msg.get("bytes")
                if not pcm:
                    continue

                # Always record the participant channel, even while the agent
                # speaks, the study needs both sides of the audio.
                self.session.store.append_user_audio(pcm)

                mark = self.vad.feed(pcm)
                if mark == "turn_ended" and self.room is None:
                    bind_reply_trace(self, self.rt)
                    observe(self, "vad", getattr(self.vad, "_trace_end", None))
                if mark:
                    self._last_activity = time.time()
                if mark == "speech_started":
                    await self._send({"type": "speech_started"})
                    # Before this frame goes to the gateway, so the pre-roll
                    # and then this frame land in order on a clean buffer.
                    await self._restart_input_buffer()
                    # The clock every held reply is judged against: a reply
                    # that BEGAN before this moment is a reaction to a
                    # colleague, not an answer to what the participant is
                    # saying now (adopt_member / _cancel_stale_holds read it).
                    self._speech_started_at = time.time()
                    self._barged = False
                    if self.room is not None:
                        # STALE-HOLD CANCEL (origin/main 6917d5b), taken as-is
                        # and with no counterpart in ours. On the native-audio
                        # route a member whose response is still active when
                        # the participant speaks NEVER answers the new turn:
                        # the speech is absorbed into the running response and
                        # the fallback request comes back empty. Cancelling at
                        # the bridge frees the model for the participant's
                        # turn. It is the difference between a member answering
                        # the next question and never answering again.
                        await self._cancel_stale_holds()
                # Cutting a character off is a SEPARATE decision from opening
                # the participant's turn, and it is taken on a separate,
                # stricter signal (see SilenceDetector.barge_in).
                #
                # It used to be taken here, on `speech_started` itself, and that
                # is the mechanism behind the report that "some of the dialogue
                # would sound really good then get cut off early". A
                # `speech_started` cancels the reply and tells the page
                # `assistant_interrupted`, and the page's handler stops every
                # audio buffer it has already scheduled — which, because the
                # gateway delivers a reply many times faster than real time, is
                # most of the reply. Measured on this branch: 87% and 65% of two
                # turns' delivered audio thrown away unheard, 79% across every
                # interrupted turn, with NOTHING on the participant's mic but
                # keyboard noise. The server transcript and the WAV are complete
                # for those turns, which is why nothing server-side and no test
                # ever saw it.
                #
                # `barge_in` is True only for speech that is both loud enough to
                # stand clear of this room's own noise floor and sustained
                # enough not to be a click, a breath or a chair. Offline on 60 s
                # of each bed, false cut-offs went 230 -> 0 (fan at RMS 600),
                # 30 -> 0 (typing), 15 -> 0 (breathing), 13 -> 0 (the page's own
                # playback bleeding into the mic). A real interjection still
                # lands, in 0.42-0.9 s of synthetic speech against 0.38-0.46 s
                # for the shipped gate: one beat later, and the beat is paid in
                # the safe direction — the character talks a moment longer
                # rather than the participant losing the rest of a sentence.
                # Live, against the same gateway, that cost did not show up at
                # all: 6 of 12 deliberate interjections cancelled the speaker
                # after, against 2 of 9 before, because the shipped detector
                # latched on the room's own noise and then could not fire again
                # until it had had 900 ms of unbroken quiet.
                barged = self.vad.barge_in and not self._was_barging
                self._was_barging = self.vad.barge_in
                if (barged and self._split_turn_continues()
                        and not self._holder_audio_sent(self.room.speaking)):
                    # THE SPLIT TURN, BEFORE ANY OF THE REPLY PLAYED (#322).
                    # The reply granted to the first part has not reached the
                    # page, so keeping it (below) only means it starts over
                    # the participant once its audio arrives (S3A 63d5d9b:
                    # Alex 1.2 s after the grant, the participant talking
                    # until 72.2). Nobody has heard a sample of it: it is cut
                    # by the ordinary barge-in below (its text forgotten, the
                    # floor released, both parts answered as one turn), and
                    # the turn waiting on the grant gives its beat back
                    # (_resume_dropped, reply_unheard_on_resume).
                    speaking_id = self.room.speaking
                    self._resume_dropped[speaking_id] = \
                        self.room.session_for(speaking_id)
                    self.session.store.event(
                        "split_turn_dropped_unheard", agent_id=speaking_id,
                        segment=self.segment,
                        since_commit_s=round(
                            self._speech_started_at
                            - self._participant_commit_at, 3),
                        window_s=_realtime.room_split_turn_s())
                elif barged and self._split_turn_continues():
                    # THE SPLIT TURN (issue #24). The participant paused, the
                    # runner closed their turn, the room granted a reply to
                    # it — and the participant was only drawing breath. The
                    # barge-in then cancelled the reply to their OWN words
                    # (S4A 2026-09-23 at 189.8: Dan granted, cut 0.05 s later,
                    # empty_response). Within ROOM_SPLIT_TURN_S of their
                    # commit this is the same turn going on: the reply is
                    # left alone, and what they say now is committed and
                    # answered as the next turn, as any other speech is.
                    self.session.store.event(
                        "split_turn_extended", agent_id=self.room.speaking,
                        segment=self.segment,
                        since_commit_s=round(
                            self._speech_started_at
                            - self._participant_commit_at, 3),
                        window_s=_realtime.room_split_turn_s())
                    barged = False
                if barged and self.room is not None and not self.room.speaking \
                        and time.time() < self._play_cursor:
                    # THE TURN IS OVER ON THE SERVER AND NOT IN THE ROOM
                    # (origin/main 169310c). Nobody holds the floor, so the two
                    # branches below have nothing to cancel -- but the page is
                    # still playing audio this runner sent minutes of wall
                    # clock ago in seconds of stream time, and the participant
                    # is talking over it. Without this the interruption is
                    # invisible: no event, no truncation, and a rater reads a
                    # participant reply to a line they were still hearing.
                    #
                    # The record gets heard_seconds / heard_text BESIDE the
                    # full line, never instead of it: ours deliberately keeps
                    # the model's whole reply and flags the shortfall, so a
                    # rater can tell a truncated DELIVERY from a bad reply.
                    self._barged = True
                    cut_now = time.time()
                    cut = self._cut_last_played(now=cut_now)
                    queued = self._queued_cuts_safe(cut_now, cut)
                    self._play_cursor = time.time()
                    RealtimeVoiceSessionRunner._cut_play_spans(self, self._play_cursor)
                    await self._send({"type": "assistant_interrupted"})
                    # The line cut off keeps only what was heard of it, in its
                    # character's conversation and as its colleagues were told
                    # it, and a line queued behind it on the page, which the
                    # page has just dropped unheard, keeps nothing (memory
                    # hygiene, pipeline 2026-10-01a). After the page has been
                    # told, and never at the microphone's expense.
                    await self._memory_after_cuts(cut, queued)
                if barged:
                    if self.room is not None and self.room.speaking:
                        # A real meeting yields to an interjection: stop the
                        # current speaker's stream so the participant is not
                        # talked over.
                        speaking_id = self.room.speaking
                        speaker = self.room.session_for(speaking_id)
                        # The instant of the cut: what the participant had
                        # heard is read at it, once, for the playback_cut
                        # below and for memory hygiene alike.
                        cut_now = time.time()
                        # The reply being cut off, named before the cancel
                        # forgets it (see _text_from_cancelled_output).
                        cut_rid = getattr(speaker, "_response_created_id", None)
                        if not isinstance(cut_rid, str):
                            cut_rid = None
                        if speaker is not None:
                            try:
                                await speaker.cancel_response()
                            except Exception:  # noqa: BLE001
                                pass
                        # Moved up from the playback_cut below, which still
                        # reads it: memory hygiene needs it first.
                        cut_st = self._member_states.get(speaking_id)
                        # Cancelling is only the first half, and for a long
                        # time it was the only half here. A cancelled response
                        # may never produce a response.done, and the member
                        # pump finalises only on response.done, so the fragment
                        # this character had already spoken — audio the
                        # participant heard, and which is already in
                        # assistant_audio_<agent>.wav — was left out of the
                        # transcript, its stage direction paired with nothing,
                        # and its text still sitting in the pump's buffer to be
                        # glued onto the front of that character's next turn.
                        # Meanwhile nothing set _response_done, so the room's
                        # floor stayed held for the full 45 s and no one could
                        # answer the participant at all. Do what the 1:1 branch
                        # below does, through the same finalize path: close the
                        # turn with whatever text arrived, flag it interrupted,
                        # empty the buffer, and release the floor.
                        entry = self._member_turns.get(speaking_id)
                        # Whether the floor holder's CURRENT reply has reached
                        # the page at all; read before the finalize below
                        # takes it down. See the playback_cut after it.
                        # (_announce marks the member state on the adopt path,
                        # the pump's own state on every other.)
                        holder_heard = (
                            bool(entry and entry[1].get("announced"))
                            or bool(getattr(self._member_states.get(speaking_id),
                                            "announced", False)))
                        agent = next(
                            (a for a in self._resolve_agents()
                             if a.id == speaking_id), None
                        )
                        # The reply this turn is, for memory hygiene: the one
                        # cut, or, in the window after its done when the
                        # bridge has forgotten it, the one on the playback
                        # clock. Kept apart from cut_rid, which alone feeds the
                        # text recovery (unchanged).
                        fin_rid = cut_rid or (getattr(cut_st, "line_rid", None)
                                              if cut_st is not None else None)
                        # Whether the floor holder's reply has begun to PLAY
                        # (it can be queued behind the line in front), and
                        # how much of it was heard at the cut: the figure the
                        # playback_cut below writes and the character keeps.
                        holder_playing = bool(
                            holder_heard and cut_st is not None
                            and cut_st.play_start is not None
                            and cut_st.play_start <= cut_now)
                        holder_heard_s = (self._heard_seconds(cut_st, now=cut_now)
                                          if holder_playing else 0.0)
                        if entry is not None and agent is not None:
                            # Nothing of this reply was heard: if the onset
                            # that cut it turns out to be no speech, the
                            # member is asked again (_rerequest_unheard_cut).
                            self._unheard_cut = None if holder_heard else {
                                "agent_id": speaking_id, "room": self.room,
                                "onset": self._speech_started_at,
                                "turns": self._turn_index, "at": cut_now}
                            buf, state = entry
                            announced_now = state["announced"]
                            # Cleared BEFORE spawning, and latched, for the
                            # same reason the 1:1 branch clears _speaking: a
                            # late response.done for the cancelled reply must
                            # find the turn already closed rather than write it
                            # a second time.
                            state["announced"] = False
                            state["barged_in"] = True
                            audio_now = state.get("audio_bytes", 0)
                            state["audio_bytes"] = 0
                            self._spawn_finalize(
                                self._finalize_member_async(
                                    agent, buf, announced_now, interrupted=True,
                                    settled=state.get("settled"),
                                    audio_bytes=audio_now,
                                    # A barge-in on a reply being re-asked
                                    # for: the retry's outcome is written
                                    # (not recovered) rather than never.
                                    retried=bool(getattr(
                                        speaker, "_retry_in_flight", False)),
                                    cut_response_id=cut_rid,
                                    response_id=fin_rid,
                                )
                            )
                        else:
                            # No live pump for the floor holder (its session
                            # died, or the room was rebuilt underneath us).
                            # There is no turn to write, but the floor still
                            # has to come back or the room goes quiet.
                            self._response_done.set()
                        # Case 1 of memory hygiene (pipeline 2026-10-01a):
                        # after the latches above, and with the finalize
                        # spawned but not yet run, so what it reads
                        # (_line_cuts) and what holds this member's next reply
                        # (the bridge's reservation) are in place before it,
                        # or anything else, can run.
                        try:
                            await self._memory_cut_floor_holder(
                                speaking_id, speaker, cut_rid, fin_rid,
                                holder_heard, cut_st, heard_s=holder_heard_s)
                        except Exception:  # noqa: BLE001 - never the mic's cost
                            pass
                        # What the participant had actually heard of the line
                        # they cut off, from the playback clock. Recorded
                        # beside the turn, not in place of it.
                        #
                        # Only for a reply the page has been sent: a floor
                        # holder granted moments ago still carries its
                        # PREVIOUS turn's clock until its first frame is
                        # announced, and that turn was written as this cut
                        # (sim 2026-09-23e: Chris granted as a follow-up,
                        # "heard 1.9 of 1.9" from his line 16 s earlier).
                        # What the participant was talking over then is the
                        # line still playing, which may be another member's
                        # (a routed turn's first reply is still granted
                        # before the last turn's line has finished playing),
                        # and that is the cut written.
                        #
                        # And only once that reply has begun to PLAY: sent,
                        # it can still be queued behind the line in front,
                        # and it was written as the cut, heard 0.0, while the
                        # line the participant actually cut had none (issue
                        # #48 (c), s_1790278989_77ee7e at 182 s and 214 s).
                        # _cut_last_played names the line playing.
                        cut = None
                        if holder_playing:
                            self._note_line_cut(speaking_id)
                            self.session.store.event(
                                "playback_cut", agent_id=speaking_id,
                                segment=self.segment,
                                heard_seconds=round(holder_heard_s, 1),
                                total_seconds=round(
                                    (cut_st.play_end or cut_st.play_start)
                                    - cut_st.play_start, 1),
                            )
                        elif (cut_now < self._play_cursor
                                and (self._last_played or {}).get("agent_id")
                                is not None):
                            cut = self._cut_last_played(now=cut_now)
                        # The floor holder's reply is left out of the queued
                        # lines only where case 1 above owns it: its reply
                        # named (cut_rid) or announced (holder_heard). With
                        # neither, fin_rid is the playback clock's line_rid,
                        # which until the new reply is announced still names
                        # the holder's PREVIOUS line; queued behind the line
                        # cut, the page has just dropped it unheard, and left
                        # out here it stayed whole in the holder's own
                        # conversation (review of 2026-10-01).
                        queued = self._queued_cuts_safe(
                            cut_now, cut,
                            fin_rid if (cut_rid or holder_heard) else None)
                        if cut_st is not None:
                            # This turn is closed now; see the pump's
                            # response_done finalize for why the mark must
                            # not outlive it.
                            cut_st.announced = False
                        self._barged = True
                        self._play_cursor = time.time()
                        RealtimeVoiceSessionRunner._cut_play_spans(self, self._play_cursor)
                        await self._send({"type": "assistant_interrupted"})
                        # The line playing, when it was not the floor
                        # holder's (or its turn was already over), and the
                        # lines queued behind it: see the no-floor branch
                        # above.
                        await self._memory_after_cuts(cut, queued)
                    elif self._reply_unheard():
                        # 1:1, the split turn (#322): see _drop_unheard_reply.
                        await self._drop_unheard_reply()
                    elif self._speaking:
                        # Barge-in: stop the agent's remaining audio, but RECORD
                        # the turn as far as it got. The words already spoken
                        # were heard by the participant and are what they are
                        # now talking over, so discarding them left a rater
                        # reading a participant reply to a line that is not in
                        # the transcript, and left this turn's stage direction
                        # paired with nothing. The agent's voice is in the
                        # assistant WAV either way, so a dropped transcript is a
                        # disagreement between the two halves of the record.
                        #
                        # This branch was unreachable in 1:1 until recently: the
                        # page muted capture on assistant_started and the
                        # worklet dropped the samples, so nothing reached the
                        # VAD while _speaking. Capture is continuous now (see
                        # static/pcm-worklet.js), so it fires on every real
                        # interruption — which is the overlap behaviour S1 and
                        # S2 exist to score.
                        self._barged_response_id = self._turn_response_id
                        await self.rt.cancel_response()
                        # Clear _speaking and hand the finalize THIS reply's
                        # buffer and direction, then detach both, exactly as the
                        # pump's own response_done path does: a late
                        # response.done for the cancelled reply then finds the
                        # turn already closed and cannot write it twice, and the
                        # next reply starts on a buffer of its own so its deltas
                        # cannot be read as the tail of this one.
                        self._speaking = False
                        buf, stop, settled = self._take_turn_buffer()
                        self._spawn_finalize(self._finalize_turn(
                            self.agent_id, self.agent, self.rt,
                            buf, self._take_direction(),
                            interrupted=True, stop=stop, settled=settled,
                            audio_bytes=self._take_turn_audio(),
                            # See the group branch above: a retry the
                            # participant talked over still gets its outcome.
                            retried=bool(getattr(self.rt, "_retry_in_flight",
                                                 False)),
                            cut_response_id=self._barged_response_id,
                        ))
                        # The page drops what it had scheduled; so does the
                        # playback clock (as the room branch does above).
                        self._play_cursor = time.time()
                        RealtimeVoiceSessionRunner._cut_play_spans(self, self._play_cursor)
                        await self._send({"type": "assistant_interrupted"})

                if self.room is not None:
                    await self.room.hear(pcm)
                else:
                    await self.rt.send_audio(pcm)
                    self._keep_for_replay(pcm)
                self._keep_preroll(pcm)

                if mark == "turn_ended":
                    # The first latency stage (turn_timing). Marked on the
                    # VAD's own mark, before any confirm window: a withdrawn
                    # end is superseded by the next one, which is the end the
                    # reply then answers.
                    _timer(self).speech_end()
                    confirm = self._end_of_turn_confirm_ms()
                    if confirm > 0 and not (self.is_group() and self.room is not None):
                        # THE PAUSE SPLIT, 1:1. The runner's bar (900 ms) fired
                        # inside a lost participant's 700-1300 ms mid-thought
                        # pause, and the commit that followed handed the
                        # gateway half a thought ("I need more context." /
                        # "What do you mean?", answered twice). The family's
                        # gateway window is 1500 ms (measured honoured), so the
                        # turn end is HELD until that much quiet has actually
                        # been heard: `confirm` more ms of sub-bar audio, counted
                        # in audio time like the detector itself. Speech that
                        # resumes inside it withdraws the end — nothing briefed,
                        # nothing committed — and the turn goes on. The VAD's
                        # own marks are untouched, so the barge-in gate, the
                        # "your turn" cue and the room path keep their timing.
                        self._turn_end_pending_ms = float(confirm)
                    else:
                        await self._on_turn_ended()
                elif self._turn_end_pending_ms is not None:
                    if mark == "speech_started" or self.vad.speaking:
                        self._turn_end_pending_ms = None
                        self.session.store.event(
                            "turn_end_withdrawn", agent_id=self.agent_id,
                            segment=self.segment,
                            confirm_ms=self._end_of_turn_confirm_ms(),
                        )
                    elif _realtime._rms(pcm) < self.vad.effective_threshold():
                        self._turn_end_pending_ms -= len(pcm) / 2 / self.vad.rate * 1000.0
                        if self._turn_end_pending_ms <= 0:
                            self._turn_end_pending_ms = None
                            await self._on_turn_ended()
        except WebSocketDisconnect:
            return
        except Exception as exc:  # noqa: BLE001, surfaced in the session log
            self.session.store.event(
                "voice_error", where="client_to_model",
                message=redact_key(str(exc)),
            )
            await self._encounter_event(
                "voice_error", detail=f"client_to_model: {exc}", severity="error",
            )

    # ── model -> participant ───────────────────────────────────────────────
    async def _model_to_client(self) -> None:
        """Relay model events, following the session across interaction changes.

        A change of character or scene gets a *new* realtime session (see
        _switch_character), so when one ends this loop picks up the next one. A
        same-character continuation keeps its session, and this loop simply
        never leaves _pump.
        """
        # When self.rt was last seen unusable, so a session that never comes
        # back ends this relay cleanly instead of spinning here forever.
        not_ready_since: Optional[float] = None
        while not self._closed:
            if self.room is not None or self._transitioning:
                # Group interactions are pumped per character by _pump_member.
                # A transition is likewise not ours: between _close_room (which
                # closes every member session, leaving ws None) and the
                # replacement session's connect(), self.rt points at a dead or
                # half-built session, and rt.events() raises
                # RuntimeError("connect() first") — which would propagate out of
                # run()'s asyncio.wait, trip the finally, and drop the
                # participant mid-encounter.
                not_ready_since = None
                await asyncio.sleep(0.5)
                continue
            rt = self.rt
            if rt is None:
                return
            if rt.ws is None:
                # Belt and braces for the same race, in case a swap happens
                # without _transitioning covering it: wait the session out
                # rather than pumping a socket that is not there.
                now = time.time()
                not_ready_since = not_ready_since or now
                if now - not_ready_since > 10.0:
                    self.session.store.event(
                        "voice_error", where="model_to_client",
                        message="realtime session never reconnected",
                    )
                    await self._encounter_event(
                        "voice_error", agent_id=self.agent_id,
                        detail="model_to_client: realtime session never "
                               "reconnected; the encounter is ending",
                        severity="error",
                    )
                    # Tell the participant before going. Returning here ends
                    # run()'s asyncio.wait cleanly, with no exception for
                    # app.py's handler to turn into an error frame and no
                    # encounter_complete either, so the page would simply stop
                    # answering someone who is still talking to it. The old
                    # behaviour at least raised RuntimeError("connect() first")
                    # and put something on screen.
                    await self._send({
                        "type": "error",
                        "message": "The connection to the conversation was lost.",
                    })
                    return
                await asyncio.sleep(0.1)
                continue
            not_ready_since = None
            await self._pump(rt)
            if self._switching:
                self._switching = False
                continue
            if await self._reconnect_after_gateway_close(rt):
                continue
            return

    async def _pump(self, rt) -> None:
        """Relay one realtime session to the participant until its stream ends.

        A thin wrapper so the console's coalescing survives every way this pump
        can end — the generator finishing, the tool_call branch returning, and
        above all _model_to_client or run()'s teardown cancelling it. A burst of
        gateway errors still being counted when the stream dies must not die
        with it: the stream that was failing is precisely the one whose total
        the researcher never got to see.
        """
        try:
            await self._pump_events(rt)
        finally:
            self._flush_console_repeats("model")

    async def _pump_events(self, rt) -> None:
        # The bridge's audio-absent clock is held while the participant is
        # talking (see voice/realtime.py AUDIO_ABSENT_S); this is how it knows.
        bind_reply_trace(self, rt)
        rt.participant_speaking = lambda: bool(self.vad.active_within())
        # And this is how it counts voiced audio per commit for the
        # transcript gate (see _record_user_turn and _tag_commit), and dates
        # each commit (issue #50).
        rt.voiced_bar = self.vad.effective_threshold
        rt.speech_began = lambda: self._speech_started_at
        # And starts the speech check as each commit goes out (pipeline
        # 2026-09-30a; _on_participant_commit).
        rt.on_commit = self._on_participant_commit
        # Until the participant has opened, a reply is held back rather than
        # relayed (pipeline 2026-09-28b; see _hold_first_reply).
        async for ev in self._hold_first_reply(rt, rt.events()):
            etype = ev["type"]

            if etype == "agent_audio":
                # Audio is the one event that can only belong to a reply that is
                # speaking NOW, so it is what ends the previous turn's settling
                # window and takes back any text that was only provisionally
                # that turn's (see _transcript_target). Both halves matter: the
                # text moves to the turn it belongs to, and the settling turn
                # stops waiting, so it can no longer consume the rest of this
                # reply's transcript — and it is written FIRST, in the order the
                # two replies actually happened, which record.json sorts on.
                rid = ev.get("response_id")
                if (not self._speaking and rid
                        and rid == self._barged_response_id
                        and getattr(rt, "discards_cancelled_output", False)):
                    # BACKSTOP for the bridge's own discard (see
                    # RealtimeVoiceSession.cancel_response): audio of the
                    # reply the participant just cut off. Played, it opened a
                    # second turn for a 0.2 s tail, which the record then
                    # flagged agent_audio_short and the participant heard as
                    # a blip after the stop. The bridge drops these before
                    # they get here; one reaching this line means it missed,
                    # so it is written per chunk, loudly.
                    self.session.store.event(
                        "cancelled_output_dropped", agent_id=self.agent_id,
                        segment=self.segment, response_id=rid,
                        where="runner",
                        audio_ms=len(ev["pcm"]) // 32)
                    continue
                late = self._end_settling() if not self._speaking else []
                await self._begin_agent_turn()
                observe(self, "page", ev.get("response_id"), _timer(self).turn_of(self.agent_id))
                self._turn_response_id = rid
                if late:
                    self._agent_text.extend(late)
                    # The participant's screen already showed this text under
                    # the previous speaker (it was relayed as it arrived), so
                    # say plainly that the record and the screen disagree here
                    # rather than leaving the move invisible.
                    self.session.store.event(
                        "transcript_reattributed", agent_id=self.agent_id,
                        segment=self.segment, text="".join(late),
                    )
                self.session.store.append_assistant_audio(ev["pcm"], agent_id=self.agent_id)
                self._turn_audio_bytes += len(ev["pcm"])
                # The same playback clock the room keeps, so the silence
                # watchdog can count from when this reply finishes playing
                # (see _quiet_since). Nothing else on the 1:1 path reads it.
                self._advance_play_cursor(self.agent_id, None, ev["pcm"])
                self._turn_audio_heard = True
                await self._send_bytes(ev["pcm"])

            elif etype == "agent_transcript_delta":
                # Transcript deltas usually arrive before the first audio chunk.
                # The client buffers them into the turn opened by
                # assistant_started, so that has to be sent first or the text is
                # dropped and the agent appears to say nothing.
                #
                # That same ordering is why a delta arriving while the previous
                # turn is settling cannot be assumed to be the previous turn's:
                # it is just as likely to be the NEXT reply opening. See
                # _transcript_target — such a delta is parked provisionally and
                # the agent_audio branch above decides which turn it belongs to.
                target = await self._transcript_target()
                if self._speaking and target is self._agent_text:
                    observe(self, "page", ev.get("response_id"), _timer(self).turn_of(self.agent_id))
                text = _resume_seam(target, ev)
                target.append(text)
                await self._send({
                    "type": "assistant_text_delta",
                    "text": text,
                    "agent_id": self.agent_id,
                })

            elif etype == "reply_missing":
                # A reply this runner asked for and the gateway never began
                # (see voice/realtime.py REQUEST_UNANSWERED_S). No turn is open,
                # so nothing is finalised; the participant is otherwise sitting
                # in dead air with a character that has "stopped hearing" them.
                await self._reply_missing(rt, self.agent_id, ev, has_floor=True)

            elif etype == "agent_transcript":
                # The gateway's own end-of-transcript event carries the WHOLE
                # line. It was being ignored while the finalizer inferred
                # completeness from a stream of deltas; take it as authoritative
                # and replace the buffer, so a turn whose text arrived piecemeal
                # after response.done is recorded whole rather than as its first
                # fragment.
                target = await self._transcript_target(whole_line=True)
                # Replace, not append: `text` is the whole reply, every output
                # item's line joined (see the bridge's transcript.done
                # branch), so a two-item reply's second line no longer
                # overwrites its first.
                target[:] = [ev["text"]]
                if target is self._agent_text:
                    # The page has the deltas; this is the line the gateway
                    # itself says was spoken, and the record keeps this one.
                    # Hand the page the same line, so a caption built from
                    # deltas the gateway then re-sent (see the bridge's
                    # transcript_restreamed) or garbled at a seam shows what
                    # the record shows.
                    await self._send({
                        "type": "assistant_text_final",
                        "text": ev["text"], "agent_id": self.agent_id,
                        "items": ev.get("items") or 1,
                    })
                # This event IS the end of the transcript stream, so say so on
                # whichever turn owns the buffer it just landed in. A finalize
                # already waiting on that turn can stop now instead of inferring
                # the same fact from a second of silence; see _await_transcript.
                if target is self._settling_text:
                    if self._settling_settled is not None:
                        self._settling_settled.set()
                else:
                    self._agent_line_settled = True

            elif etype == "cancelled_output":
                # What the gateway sent for a reply after it was cancelled
                # (a barge-in), dropped by the bridge rather than played or
                # recorded as a turn. Written with its text and duration so
                # the record still holds everything the model produced.
                _record_cancelled_output(self.session.store, self.agent_id,
                                         self.segment, ev)
                self._note_cancelled_output(ev)
                if (not self._speaking and self._settling_settled is not None
                        and ev.get("response_id") == self._barged_response_id
                        and not ev.get("late")):
                    # The cut-off turn is waiting on its transcript, which
                    # was part of what was dropped: nothing more is coming.
                    self._settling_settled.set()

            elif etype == "user_transcript":
                # Gemini Live transcribes the participant for us, no separate
                # STT service. _record_user_turn forwards it to the client and
                # researcher views, and drops duplicates and playback echo.
                # The gateway has heard the participant up to here, so there
                # is nothing to replay (see REPLAY_KEEP_S). Not on a probe
                # pad's transcript: that commit held none of their audio.
                if not ev.get("probe"):
                    self._replay_pcm.clear()
                    self._replay_pending = False
                await self._record_user_turn(ev["text"], **_turn_meta(ev))

            elif etype == "transcript_restreamed":
                # The gateway sent this reply's transcript a second time inside
                # the same response; the bridge swallowed the repeat. On the
                # record so a doubled caption, if one ever reappears, can be
                # told from a doubled line.
                self.session.store.event(
                    "transcript_restreamed", agent_id=self.agent_id,
                    segment=self.segment)

            elif etype == "response_done":
                # A reply boundary, and the one that fires even when EVERY audio
                # frame of the reply was corrupt (in which case no turn was ever
                # begun and _begin_agent_turn never ran). Rearming here is what
                # makes the transient-error notice above "one per reply" rather
                # than one per encounter.
                self._transient_error_notified = False
                # The console frame is latched per reply for the same reason and
                # on the same boundary, so the two surfaces agree about what a
                # reply's worth of corrupt audio was. This flush is what sends
                # the total; without it the count would be carried into the next
                # reply and reported against the wrong one.
                self._flush_console_repeats("model")
                if ev.get("stale"):
                    # The done of a reply the bridge had already closed out -
                    # cancelled at a barge-in, or ended by a watchdog - arriving
                    # late under its own id (see RealtimeVoiceSession
                    # ._response_created_id). It is not a boundary of whatever
                    # is streaming now: measured live, treated as one it ended
                    # a healthy reply's turn mid-stream and then had that reply
                    # judged truncated and re-spoken.
                    continue
                if not ev.get("retry_reason") and rt is self._commit_reply_rt:
                    self._commit_reply_rt = None
                # Do not finalise here. The gateway can deliver transcript
                # events AFTER response.done, so reading the buffer now yields
                # an empty turn, audio with no text, which is unscoreable.
                # Snapshot the speaker's identity at spawn time: if the
                # participant advances during the grace wait, self.agent_id/rt
                # change and the closing turn would be recorded under the NEXT
                # character.
                if not self._speaking:
                    # The gateway repeats response.done for a reply that this
                    # runner has already closed (a barge-in finalises early).
                    # Without this the duplicate would wait out the whole grace
                    # on a fresh, empty buffer and log a phantom turn.
                    if ev.get("undelivered"):
                        # Not a repeat: a reply asked for, named by the
                        # gateway, and ended with nothing in it (see the
                        # bridge's _undelivered). No turn to close; dropped
                        # here it went unrecorded and was never asked for
                        # again (S2A 2026-09-29, four lines in a row).
                        await self._reply_missing(rt, self.agent_id,
                                                  ev["undelivered"], has_floor=True)
                    continue
                if ev.get("retry_reason") and await self._retry_reply(
                        rt, self.agent_id, ev):
                    # The gateway lost this reply's voice and has been asked
                    # for it again (see _retry_reply). The turn stays OPEN:
                    # `_speaking` is left up so the fresh reply's deltas and
                    # audio land in this same turn rather than opening a second
                    # assistant_started on the page, and its buffer and byte
                    # count start over so the record holds the line that was
                    # actually heard, not the abandoned head glued onto it. The
                    # pending stage direction is untouched; it pairs with the
                    # turn, whichever attempt delivers it.
                    self._agent_text = []
                    self._turn_audio_bytes = 0
                    self._agent_line_settled = False
                    continue
                self._speaking = False
                # The buffer and the pending direction go WITH the turn, and
                # leave the runner. Sharing one buffer across replies is how a
                # grace wait came to consume the NEXT reply's transcript and
                # record it as this turn's line; sharing the direction slot is
                # how turn N's line came to be paired with turn N+1's stage
                # direction while turn N+1 was logged as unsteered. Both are
                # snapshots now, like agent_id/agent/rt beside them, and so is
                # the settling gate the buffer comes with.
                buf, stop, settled = self._take_turn_buffer()
                self._spawn_finalize(self._finalize_turn(
                    self.agent_id, self.agent, self.rt,
                    buf, self._take_direction(), stop=stop, settled=settled,
                    # R15: the bridge sets this on the response_done it
                    # synthesises for a reply the gateway abandoned mid-sentence
                    # (a stall, an `error` frame, or the socket going away). It
                    # was being dropped here, so a truncated delivery was
                    # written to the record as a complete one and a rater
                    # comparing the stage direction to the line had nothing to
                    # tell a cut-off line from a bad one. It also clamps the
                    # grace to 1 s, which is the whole budget worth spending on
                    # a transcript that a dead session will never send.
                    interrupted=bool(ev.get("interrupted")),
                    audio_bytes=self._take_turn_audio(),
                    # Whether the GATEWAY closed this reply's audio stream or
                    # simply stopped sending; see voice/realtime.py. Carried so
                    # a short turn can say which side of the gateway lost it.
                    audio_unterminated=bool(ev.get("audio_unterminated")),
                    # Whether this reply was the turn's one retry, so the record
                    # can say whether the second attempt was heard whole.
                    retried=bool(ev.get("retried")),
                    reply_end=_reply_end(ev),
                ))

            elif etype == "tool_call":
                if await self._on_tool_call(rt, ev):
                    return

            elif etype == "error":
                # Every error is recorded, always: the per-occurrence row is how
                # an analyst sees how much audio a bad stream cost.
                self.session.store.event(
                    "voice_error", where="model", message=redact_key(ev["message"])
                )
                # The console gets one frame per BURST, not one per chunk, and
                # gets it without this loop ever awaiting a researcher socket:
                # agent_audio is relayed from the same async-for a few branches
                # up, so an awaited console send here would let a researcher
                # whose browser has stopped reading backpressure the
                # participant's audio. That could not happen before the console
                # existed and must not become possible because of it.
                self._voice_error_soon(
                    source="model", gateway_text=ev["message"],
                    transient=bool(ev.get("transient")),
                    agent_id=self.agent_id,
                )
                if ev.get("benign"):
                    # Recorded above; nothing for the participant to know
                    # (a cancel with nothing to cancel, see voice/realtime.py).
                    continue
                if ev.get("transient"):
                    # A fault the session survived — a discarded audio chunk,
                    # not a lost turn (see voice/realtime.py). Audio deltas
                    # arrive every few tens of milliseconds, so relaying one of
                    # these per chunk filled the participant's transcript with
                    # dozens of identical "Something went wrong" lines
                    # mid-conversation. Tell them once per reply: enough to
                    # explain the glitch they just heard, not enough to bury the
                    # conversation or to hide a REAL error frame behind a wall
                    # of noise.
                    if self._transient_error_notified:
                        continue
                    self._transient_error_notified = True
                # The gateway's own words go to the participant's browser, so
                # this is the one error string in the runner that leaves the
                # building verbatim; a 401 body that echoes the credential back
                # would otherwise be handed to a publicly recruited stranger.
                #
                # As `error` unless the bridge marked the fault `recoverable`
                # — a stall or a cut-off reply the encounter goes on past, or
                # a socket the gateway closed, which _model_to_client rebuilds
                # (and says `error` itself only when it cannot). Those used to
                # go out as `error` too, and the page reads ANY `error` frame
                # as "the server stated a failure": the next socket drop,
                # whatever its cause, is then the fatal kind, and the SECOND
                # fatal drop hides the Reconnect button. That is the
                # "connection lost and I couldn't retry": one 47 s gateway
                # stall earlier in the encounter had already spent the
                # participant's retry. A notice frame carries the same text
                # for a page that wants it and asserts nothing about whether
                # the encounter can continue. A fault with no such mark (a
                # refused key, a corrupt chunk) still reaches the participant
                # as it always did.
                await self._send({
                    "type": "voice_notice" if ev.get("recoverable") else "error",
                    "message": redact_key(ev["message"]),
                    "transient": bool(ev.get("transient")),
                })
                if (ev.get("retry_unanswered") and self.room is None
                        and not self._closed and rt is self.rt):
                    # The gateway ignored a request and then its retry. On
                    # every live measurement that socket is dead and the
                    # gateway drops it 22-38 s later with no close frame;
                    # waiting for that is dead air, and everything the
                    # participant says into it is lost. Close it now and let
                    # _model_to_client rebuild the session as this character —
                    # marked, because a close of our own is otherwise the
                    # deliberate kind it must not rebuild after — and replay
                    # the unanswered line into the new one.
                    self._rebuild_for_replay = True
                    self.session.store.event(
                        "gateway_socket_abandoned", agent_id=self.agent_id,
                        segment=self.segment, waited_s=ev.get("waited_s"),
                        replay_ms=len(self._replay_pcm) // 32,
                    )
                    await rt.close()
                    return

    def _keep_for_replay(self, pcm: bytes) -> None:
        """Hold the participant's 1:1 audio for a possible replay, bounded to
        the last REPLAY_KEEP_S seconds (see REPLAY_KEEP_S)."""
        self._replay_pcm += pcm
        cap = int(REPLAY_KEEP_S * self.vad.rate) * 2
        if len(self._replay_pcm) > cap:
            del self._replay_pcm[:len(self._replay_pcm) - cap]

    def _replay_speech(self) -> bytes:
        """The held participant audio, compacted for replay: leading quiet
        dropped, every run of quiet inside it cut to REPLAY_PAUSE_MS, the
        whole capped to the last REPLAY_MAX_S seconds. Empty when it holds
        less than REPLAY_MIN_SPEECH_MS of anything voice-like, so a stretch of
        room tone is never put in front of the model as a turn.

        Voice-like is the VAD's own hint bar (SilenceDetector.hint_threshold),
        the one that fires on a soft voice, so a quiet speaker's line is
        replayed and not trimmed away as silence."""
        pcm = bytes(self._replay_pcm)
        frame = int(self.vad.rate * 0.02) * 2
        if not pcm or frame <= 0:
            return b""
        bar = self.vad.hint_threshold()
        keep_quiet = max(1, REPLAY_PAUSE_MS // 20)
        out = bytearray()
        quiet_run = 0
        speech_ms = 0
        leading = True
        for i in range(0, len(pcm) - frame + 1, frame):
            f = pcm[i:i + frame]
            if _realtime._rms(f) >= bar:
                leading = False
                quiet_run = 0
                speech_ms += 20
                out += f
            elif not leading:
                quiet_run += 1
                if quiet_run <= keep_quiet:
                    out += f
        if speech_ms < REPLAY_MIN_SPEECH_MS:
            return b""
        cap = int(REPLAY_MAX_S * self.vad.rate) * 2
        return bytes(out[-cap:])

    def _keep_preroll(self, pcm: bytes) -> None:
        """The last INPUT_PREROLL_MS of participant audio (see
        _restart_input_buffer)."""
        self._preroll += pcm
        cap = int(_realtime.input_preroll_ms() * self.vad.rate / 1000) * 2
        if len(self._preroll) > cap:
            del self._preroll[:len(self._preroll) - cap]

    async def _restart_input_buffer(self) -> None:
        """On the participant's first speech_started after a commit, start the
        gateway's buffer again from the pre-roll (issue #21).

        Without this a turn was committed with everything since the previous
        commit, up to 44 s of mostly room tone, and the transcriber filled it
        in. The bridge allows one restart per commit (input_restart_due), so a
        later speech_started, whose uncommitted audio is the participant's own
        words (a commit_turn that returned early because a reply was in
        flight), never clears. Two more states where the buffer holds words
        not yet committed, and where this therefore does nothing:

          * a 1:1 turn end being confirmed (_turn_end_pending_ms): the speech
            now starting withdraws that end, and the first half of the
            thought is in the buffer;
          * a room turn still waiting for its transcript
            (_group_turn_waiting).

        Only on a route whose buffer is ours alone (owns_input_buffer), in 1:1
        and on the room's scribe. The discarded audio stays in user_audio.wav;
        what went is written as input_buffer_cleared."""
        if not _realtime.input_restart_enabled() or self._closed:
            return
        if self._turn_end_pending_ms is not None:
            return
        try:
            preroll = bytes(self._preroll)
            if self.room is not None:
                if self._group_turn_waiting:
                    return
                restart = getattr(self.room, "restart_participant_buffer", None)
                gone = await restart(preroll) if restart is not None else None
                channel = "scribe"
            else:
                rt = self.rt
                due = getattr(rt, "input_restart_due", None)
                if rt is None or due is None or not due():
                    return
                gone = await rt.restart_input(preroll)
                channel = "voice"
            if gone is None:
                return
            # `discarded_*` is what left the gateway's copy for good: the
            # buffer less the pre-roll that went straight back in.
            self.session.store.event(
                "input_buffer_cleared", reason="speech_started",
                channel=channel, segment=self.segment,
                preroll_ms=int(len(preroll) / 2 / self.vad.rate * 1000),
                buffer_ms=gone.get("buffer_ms"),
                discarded_ms=max(0, (gone.get("buffer_ms") or 0)
                                 - (gone.get("resent_ms") or 0)),
                discarded_voiced_ms=max(0, (gone.get("buffer_voiced_ms") or 0)
                                        - (gone.get("resent_voiced_ms") or 0)),
            )
        except Exception as exc:  # noqa: BLE001 - never cost the turn itself
            self.session.store.event(
                "voice_error", where="restart_input",
                message=redact_key(str(exc)))

    async def _probe_commit(self) -> bool:
        """The 1:1 silence probe's pad and commit (handoff and beat probes).
        True when a commit went out (the hand-off retries one that did not).

        Through the bridge's commit_probe, which clears the buffer first and
        tags the commit, so the pad's transcript is suppressed as probe_pad
        rather than recorded as something the participant said (issue #21).
        A bridge without it (a test fake) gets the old pad-and-commit."""
        probe = getattr(self.rt, "commit_probe", None)
        if probe is None:
            await self.rt.send_audio(b"\x00" * 3200)
            return await self.rt.commit_turn() is not False
        info = await probe(b"\x00" * 3200)
        if info is None:
            return False
        if info.get("cleared"):
            self.session.store.event(
                "input_buffer_cleared", reason="probe", channel="voice",
                segment=self.segment, discarded_ms=info.get("buffer_ms"),
                discarded_voiced_ms=info.get("buffer_voiced_ms"))
        elif getattr(self.rt, "owns_input_buffer", False):
            # The buffer held the participant's own words, uncommitted; they
            # go to the gateway as their turn, gated like any other.
            self.session.store.event(
                "probe_buffer_kept", segment=self.segment,
                buffer_ms=info.get("buffer_ms"),
                buffer_voiced_ms=info.get("buffer_voiced_ms"))
        return True

    async def _handle_client_command(self, raw: str) -> None:
        """Control messages from the participant UI."""
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if msg.get("type") == "playback":
            # The page saying a turn's first chunk started playing, or its
            # scheduled audio ended (static/v2.html; server/turn_timing.py).
            _timer(self).ack(msg)
            if msg.get("phase") == "end":
                # The real end of that line's audio, which is what the turn
                # cue waits for (issue #49), and the follow-up gap too.
                self._heard_end_at = time.time()
                turn = msg.get("turn")
                if isinstance(turn, int) and not isinstance(turn, bool):
                    # And the end of every line before it: the page plays all
                    # of them on one queue (playbackTime), so an end for this
                    # one means each earlier line has finished or been
                    # stopped. The page acks only the line it closed with
                    # assistant_done; one whose currentTurn a second
                    # assistant_started replaced is never acked, and waiting
                    # for it was what held the cue shut (review of 850b08e).
                    for older in [s for s in self._cue_turns if s <= turn]:
                        self._cue_turns.pop(older, None)
                await self._maybe_turn_open()
            return
        if msg.get("type") == "client_audio_settings":
            self._record_client_audio(msg)
            return
        if msg.get("type") != "advance_interaction":
            return
        # At the stop a move-on is the ceiling's, as a turn finishing there is
        # (_maybe_advance): the encounter completes as ceiling_reached.
        if await self._at_ceiling():
            return
        # Moving on cannot complete the encounter before the study's floor;
        # between interactions it is never held.
        if await self._hold_at_floor("move_on"):
            return
        # The participant chose to move on. Their judgement about when a
        # conversation is finished is better than a turn counter, so this
        # bypasses the pacing gates, but the beats they skipped are recorded,
        # because an encounter that skipped scored moments must not look
        # complete.
        remaining = [t["id"] for t in self._triggers()[self._trigger_idx:]]
        self.session.store.event(
            "advance_requested",
            interaction=self._interaction_id(),
            turns=self._turns_this_interaction,
            seconds=round(time.time() - self._interaction_started_at, 1),
            skipped_triggers=remaining,
        )
        self._turns_this_interaction = 0
        if not await self._advance_segment():
            await self._send({"type": "encounter_complete"})

    # Whitelisted, so nothing the page sends beyond the capture facts reaches
    # the trail: no deviceId, no groupId, no device label (a label can carry
    # the owner's name, "Jane's AirPods"). Values are typed and bounded.
    _CLIENT_AUDIO_KEYS = (
        "sampleRate", "channelCount", "echoCancellation", "noiseSuppression",
        "autoGainControl", "latency", "sampleSize",
        "contextSampleRate", "baseLatency", "outputLatency",
    )

    def _record_client_audio(self, msg: dict) -> None:
        """The participant's microphone as the browser reports it: the track's
        getSettings(), the AudioContext's rate, and the user agent. Issue #21:
        the tester's chain was near-digitally silent for most of 09-23 and
        nothing said which device or browser it was. Record only; nothing
        here changes how the audio is handled."""
        reports = getattr(self, "_client_audio_reports", 0)
        if reports >= 4:
            return
        self._client_audio_reports = reports + 1
        raw = msg.get("settings")
        raw = raw if isinstance(raw, dict) else {}
        settings = {}
        for key in self._CLIENT_AUDIO_KEYS:
            if key not in raw:
                continue       # absent is not the same fact as reported-null
            v = raw.get(key)
            if isinstance(v, bool) or v is None:
                settings[key] = v
            elif isinstance(v, (int, float)) and math.isfinite(v):
                settings[key] = round(float(v), 6) if isinstance(v, float) else v
            elif isinstance(v, str):
                settings[key] = v[:40]
        # From the socket's own upgrade request rather than from the page:
        # the same string navigator.userAgent returns, and the page is kept
        # from reading it at all (tests/test_browser_compat.py).
        ua = None
        try:
            ua = self.ws.headers.get("user-agent")
        except Exception:  # noqa: BLE001 - a socket double without headers
            ua = None
        self.session.store.event(
            "client_audio_settings", settings=settings,
            user_agent=ua[:400] if isinstance(ua, str) else None,
        )

    # ── the participant opens (pipeline 2026-09-28b) ─────────────────────
    #
    # The researchers' rule (2026-09-28, confirmed 2026-09-29): no character
    # says anything first. At the start of every encounter, 1:1 and rooms, and
    # at S1's hand-off to Sam or Drew, the characters stay silent until the
    # participant's first ACCEPTED line: a user_turn, not a line a gate
    # suppressed (no_speech, a sound tag, a probe pad, an echo, an empty or
    # implausible transcript). Nothing makes a character speak before it: no
    # room opener, no probe or hand-off line (_silence_watchdog), no reply to
    # an unaccepted line (_hold_first_reply), no room turn routed on nothing
    # (_run_group_turn), no re-ask or replay (_reply_missing, the reconnect).
    # A beat written as the opener is briefed at the participant's first turn
    # end, as every 1:1 beat is, so its direction applies to the reply to that
    # line; if the line is not accepted the beat is given back. It does not
    # apply later in the same conversation with the same character (S2
    # i1 -> i2). If the participant stays silent only the page repeats its
    # cue.

    # The 1:1 bridge events that make up a character's reply (_hold_first_reply).
    _REPLY_EVENTS = frozenset((
        "agent_audio", "agent_transcript_delta", "agent_transcript",
        "response_done", "tool_call"))

    async def _await_participant(self, reason: str) -> None:
        """Arm the rule for the conversation just entered, and tell the page.

        `reason` is "start" (run) or "handoff" (somebody new, _enter). Written
        as awaiting_participant; the page shows its start cue ("You start the
        conversation. Say hello when you're ready." / "You're now with Sam.
        You start.") until participant_opened."""
        self._awaiting_participant = True
        self._awaiting_reason = reason
        self._awaiting_since = time.time()
        self._conversation_opened_at = None
        present = self._resolve_agents()
        if self._interaction_mode() == "one_to_one_series" or not self.is_group():
            present = [self.agent]
        names = [a.name for a in present]
        self.session.store.event(
            "awaiting_participant", reason=reason, segment=self.segment,
            interaction=self._interaction_id(), agent_id=self.agent_id,
            names=names, elapsed_s=round(self._encounter_elapsed(), 3))
        await self._send({"type": "awaiting_participant", "reason": reason,
                          "agent_id": self.agent_id, "names": names})

    def _prepare_participant_opened(self) -> Optional[dict]:
        """The participant's first accepted line of this conversation has just
        been recorded (_record_user_turn): the characters may answer it.
        Written as participant_opened, with where it fell on the encounter
        clock and how long they took; the encounter's first is what the 7:00
        floor counts from (_floor_elapsed)."""
        if not self._awaiting_participant:
            return
        now = time.time()
        first = self._first_line_at is None
        self._awaiting_participant = False
        self._conversation_opened_at = now
        if first:
            self._first_line_at = now
        fields = dict(
            reason=self._awaiting_reason, first_of_encounter=first,
            elapsed_s=round(self._encounter_elapsed(), 3),
            waited_s=round(now - self._awaiting_since, 3),
            utterance=self._user_utterances, segment=self.segment,
            interaction=self._interaction_id(), agent_id=self.agent_id)
        self.session.store.event("participant_opened", **fields)
        return fields

    async def _note_participant_opened(self, *, fields=None) -> None:
        if fields is None:
            fields = self._prepare_participant_opened()
        if fields is None:
            return
        await self._send({"type": "participant_opened", "reason": fields["reason"],
                          "first_of_encounter": fields["first_of_encounter"]})
        hearing = getattr(self.room, "hearing", None)
        pending = hearing.pending_turn if hearing is not None else None
        if (self.is_group() and self.room is not None
                and (getattr(self, "_unrouted_user_texts", None)
                     or (pending is not None and hearing.accepted(pending)
                         and not pending.granted))
                and not self._group_turn_waiting):
            # A room line whose transcript landed after its turn stopped
            # waiting for it (ROUTE_TRANSCRIPT_WAIT): that turn was skipped
            # as awaiting_participant, and no turn is left to route the line
            # now accepted, so the next character to speak would be the
            # silence probe's. Routed now, as it would have been in time.
            self._spawn_group_turn(self._run_group_turn(**(
                {"text_turn": pending} if hearing is not None else {})))

    async def _hold_first_reply(self, rt, source):
        """The 1:1 bridge stream, with any reply held back while the
        participant has not opened.

        On the gpt route our commit itself starts the reply, and the
        transcript that says what was committed arrives 0.6-1.6 s later, not
        always before the reply's first audio; native-audio fires its own
        reply at speech plus silence, noise included. So until an accepted
        line, a reply's frames are kept in order, not relayed, and the next
        transcript decides. Accepted: they go out as they came, except those
        that arrived before that line's own commit, which answer an earlier
        line nobody accepted. Not accepted: they are dropped, the reply is
        cancelled where the route can cancel it (and the rest of it dropped as
        it arrives where it cannot), and the beat briefed for it is given back
        (_retract_withdrawn_beat). A later commit than the rejected line's is
        the participant speaking again, and what answers it is kept. A commit
        no transcript will come for (an empty or failed transcription, the
        bridge's transcript_missing) is a line nobody accepted too, decided
        while its reply is still in flight rather than left held. Whatever is
        still held when the stream ends (teardown, a dropped socket) is
        written as first_reply_withheld, why stream_ended."""
        held: list = []          # (arrived_at, event)
        dropping = False
        try:
            async for ev in source:
                etype = ev.get("type")
                if etype in self._REPLY_EVENTS and rt is self.rt:
                    if dropping:
                        dropping = etype != "response_done"
                        continue
                    if self._awaiting_participant:
                        if etype == "agent_audio":
                            observe(self, "stamp", ev.get("response_id"), "first_output_hold_started")
                        held.append((time.time(), ev))
                        continue
                yield ev
                if (etype not in ("user_transcript", "transcript_missing")
                        or ev.get("probe") or rt is not self.rt):
                    continue
                latest = getattr(rt, "last_commit_at", None)
                if not self._awaiting_participant:
                    if held:
                        # From the latest commit, where it is later than this
                        # line's: what began before it was cut at that turn
                        # end (_end_participant_turn), or answers only the
                        # part before it, and the reply to it answers both.
                        since = ev.get("committed_at") or 0.0
                        if isinstance(latest, (int, float)):
                            since = max(since, latest)
                        keep = [h for at, h in held if at >= since]
                        for at, h in held:
                            if at < since:
                                observe(self, "stamp", h.get("response_id"), "first_output_withheld")
                        self._note_first_reply("first_reply_released", held, len(keep))
                        held = []
                        for h in keep:
                            observe(self, "stamp", h.get("response_id"), "first_output_hold_released", release_commit_item_id=ev.get("item_id"))
                            yield h
                    continue
                committed_at = ev.get("committed_at")
                later = (isinstance(latest, (int, float)) and committed_at is not None
                         and latest > committed_at)
                gone = [(at, h) for at, h in held if not later or at < latest]
                held = [(at, h) for at, h in held if later and at >= latest]
                cancel = None
                if not later and (getattr(rt, "responding", False)
                                  or getattr(rt, "autofire_active", False)):
                    fn = getattr(rt, "cancel_unheard_reply", None)
                    rid = await fn() if fn is not None else None
                    cancel = "not_on_this_route" if rid is None else "cancelled"
                    dropping = rid is None
                for _, h in gone:
                    observe(self, "stamp", h.get("response_id"), "first_output_withheld")
                if gone or cancel:
                    self._note_first_reply("first_reply_withheld", gone, 0,
                                           cancel=cancel, dropping=dropping,
                                           why=ev.get("why", "not_accepted"))
                if not later:
                    self._retract_withdrawn_beat()
        finally:
            if held:
                self._note_first_reply("first_reply_withheld", held, 0,
                                       why="stream_ended")

    def _note_first_reply(self, kind: str, held: list, released: int, **extra) -> None:
        """first_reply_released / first_reply_withheld, with what the model
        produced, so the record keeps every frame it did not relay.
        `left_in_conversation`: a dropped reply the gateway finished without
        a cancel stays in its conversation, so the model's next reply follows
        a line the participant never heard."""
        dropped = held[:len(held) - released] if kind == "first_reply_released" else held
        self.session.store.event(
            kind, agent_id=self.agent_id, segment=self.segment,
            interaction=self._interaction_id(), released_frames=released,
            dropped_frames=len(dropped),
            dropped_audio_ms=sum(len(h.get("pcm") or b"") for _, h in dropped
                                 if h.get("type") == "agent_audio") // 32,
            dropped_text="".join(h.get("text") or "" for _, h in dropped
                                 if h.get("type") == "agent_transcript_delta") or None,
            left_in_conversation=any(
                h.get("type") == "response_done" and not h.get("stale")
                and not h.get("cancelled") for _, h in dropped),
            **extra)

    # ── the encounter clock ──────────────────────────────────────────────
    #
    # WHICH CLOCK EACH LIMIT COUNTS ON (pipeline 2026-09-28b). The 12:00
    # ceiling (and the 11:00 warning before it) is a hard wall-clock cap from
    # encounter start (_encounter_elapsed): it never moves, however long the
    # participant took to start. The 7:00 move-on floor counts from the
    # participant's first accepted line of the encounter (_floor_elapsed), and
    # the S1 2:00 hand-off timebox from their first line in that conversation
    # (_timebox_elapsed): time with nobody saying anything is not
    # conversation. A participant who waits long enough meets the ceiling
    # before the floor, and the ceiling wins.
    def _encounter_elapsed(self) -> float:
        return time.time() - self._encounter_started_at

    def _floor_elapsed(self) -> float:
        """Seconds on the 7:00 floor's clock: since the encounter's first
        accepted participant line, 0 before it."""
        at = self._first_line_at
        return 0.0 if at is None else time.time() - at

    def _timebox_elapsed(self) -> float:
        """Seconds on the S1 timebox's clock: since the later of this
        interaction's start and the participant's first line in this
        conversation, 0 while that line has not come."""
        if self._awaiting_participant:
            return 0.0
        opened = self._conversation_opened_at or 0.0
        return time.time() - max(self._interaction_started_at, opened)

    def _is_last_segment(self) -> bool:
        """True when advancing from here would complete the encounter."""
        if self._interaction_mode() == "one_to_one_series" \
                and self._series_idx + 1 < len(self._resolve_agents()):
            return False
        return self.segment + 1 >= len(self.interactions)

    def _no_minimum(self) -> bool:
        """An invite-link call (server/entry_codes.py): no floor, and no
        notice that one has passed. The automatic exits are still held to the
        ceiling, so a character cannot end it early."""
        return bool(getattr(self.session, "no_minimum", False))

    def _floor_open(self) -> bool:
        if self._no_minimum():
            return True
        from .storage import encounter_timing
        return self._floor_elapsed() >= encounter_timing()["min_seconds"]

    async def _hold_at_floor(self, reason: str) -> bool:
        """If the participant's move-on would complete the encounter before
        the floor, record it and say so.

        Returns True when the caller must NOT complete the encounter. Only the
        exit that would end the encounter is held: moving from one interaction
        to the next is never gated, because the per-interaction floors already
        pace those and the participant still has the later scenes to fill.
        Withdrawal does not come through here at all, and neither, since
        2026-09-28, do the automatic exits (the actor's end tool, the
        auto-advance): those are held to the ceiling (_hold_to_ceiling).
        """
        if not self._is_last_segment() or self._floor_open():
            return False
        from .storage import encounter_timing
        t = encounter_timing()
        # The floor counts from the participant's first line and the ceiling
        # from the start (28b), so a late opener meets the ceiling first: the
        # nearer of the two is when this conversation can be left at all.
        left = max(0.0, min(t["min_seconds"] - self._floor_elapsed(),
                            t["max_seconds"] - self._encounter_elapsed()))
        if not self._floor_held_noted:
            self._floor_held_noted = True
            self.session.store.event(
                "floor_held", reason=reason,
                elapsed_s=round(self._encounter_elapsed(), 1),
                floor_elapsed_s=round(self._floor_elapsed(), 1),
                seconds_left=round(left, 1),
            )
        await self._send({"type": "floor_held", "reason": reason,
                          "seconds_left": round(left)})
        return True

    async def _hold_to_ceiling(self, reason: str) -> bool:
        """THE END POLICY OF 2026-09-28 (issue #34). True when an automatic
        exit (`reason`: "end_conversation", the actor's tool, or
        "auto_advance", the beats being spent) must NOT complete the encounter.

        The researchers' decision: from 7:00 the participant may move on, and
        may keep talking until 12:00; nothing ends the encounter by itself
        before the ceiling. Until then the last interaction completed at the
        first finished turn past 7:00 once its beats were spent, or once the
        character had called end_conversation (s_1790273626_376454: the call
        at 318.8 s was held, and the next turn past 420 s ended it, 429.0 s;
        the reporter saw the camera go off mid-conversation). So in the last
        interaction these are held until ENCOUNTER_MAX_SECONDS, where
        _at_ceiling ends it; moving between interactions is never held.

        Written once per reason as auto_end_held. Before the floor the page
        is also sent floor_held, as it was, so a goodbye from the character
        is followed by "keep going"; after it the page already says the
        participant may move on (move_on_open) and nothing more is sent."""
        if not self._is_last_segment():
            return False
        from .storage import encounter_timing
        t = encounter_timing()
        elapsed = self._encounter_elapsed()
        if elapsed >= t["max_seconds"]:
            return False
        if reason not in self._auto_end_held_noted:
            self._auto_end_held_noted.add(reason)
            self.session.store.event(
                "auto_end_held", reason=reason, elapsed_s=round(elapsed, 1),
                seconds_to_ceiling=round(t["max_seconds"] - elapsed, 1),
                interaction=self._interaction_id(), segment=self.segment,
            )
        if reason == "end_conversation" and not self._floor_open():
            # The nearer of the floor and the ceiling, as _hold_at_floor.
            await self._send({
                "type": "floor_held", "reason": reason,
                "seconds_left": round(max(0.0, min(t["min_seconds"]
                                                   - self._floor_elapsed(),
                                                   t["max_seconds"] - elapsed))),
            })
        return True

    async def _on_tool_call(self, rt, ev: dict) -> bool:
        """The 1:1 actor's end_conversation call. True when it completed the
        encounter (the pump then returns).

        Between interactions it advances, as always (S1's hand-off, S2's
        i1 -> i2). In the last interaction it is held until the ceiling
        (_hold_to_ceiling) and answered (_answer_held_call), so the
        character keeps speaking instead of leaving the participant in
        silence: s_1790278762_09bcbb (gpt, 2026-09-24c) held a call 1.5 s
        before the floor and then had no event at all for 140 s. At the stop
        it is the ceiling's (_at_ceiling), whichever interaction it is in."""
        self.session.store.event(
            "tool_call", name=ev.get("name"), segment=self.segment
        )
        if await self._at_ceiling():
            # Over, as below: nothing may rebuild a session after the end.
            self._closed = True
            return True
        if await self._hold_to_ceiling("end_conversation"):
            await self._answer_held_call(rt, ev, agent_id=self.agent_id,
                                         ask_reply=True)
            return False
        if self._call_in_place_of_the_closing_line():
            # Briefed to say the closing line, the character called the tool
            # and said nothing: S1A sim 2026-11-28 (s_1795910542_6c0026),
            # Riley at 70.3 s, and Sam was there with no goodbye. Held once,
            # like a call before the ceiling, and the reply asked for is still
            # under the note (pipeline 2026-11-28a).
            self._handoff_end_held = True
            self.session.store.event(
                "handoff_end_held", interaction=self._interaction_id(),
                segment=self.segment, agent_id=self.agent_id)
            await self._answer_held_call(rt, ev, agent_id=self.agent_id,
                                         ask_reply=True,
                                         reason="closing_line_owed")
            return False
        if not await self._advance_segment():
            await self._send({"type": "encounter_complete"})
            # Over: returning with the runner still open read to
            # _model_to_client as the gateway closing a live encounter, and it
            # rebuilt a session after the end (fix/gemini-native 69e6fbb).
            self._closed = True
            return True
        return False

    def _call_in_place_of_the_closing_line(self) -> bool:
        """Whether an end_conversation call just made stands where the
        closing line should: the hand-off is briefed, its note has not been
        taken by a reply, this reply has said nothing, and no such call was
        held before in this hand-off."""
        return bool(
            not self.is_group() and self._handoff_briefed
            and not self._handoff_end_held
            and (self._pending_direction or {}).get("source") == "handoff"
            and not self._speaking
            and not "".join(self._agent_text or []).strip())

    async def _answer_held_call(self, rt, ev: dict, *, agent_id: Optional[str],
                                ask_reply: bool,
                                reason: str = "held_to_ceiling") -> None:
        """Answer a held end_conversation call: its function_call_output
        (TOOL_CALL_CONTINUES, "the conversation goes on, do not call it again
        yet"), and on a route that answers an output only when asked
        (tool_output "request": gpt) a reply once the one that made the call
        is over (_reply_after_held_call), where `ask_reply` (1:1; a room's
        floor decides who speaks). Written as tool_call_answered. A route
        whose row says nothing (tool_output None) is left as it was."""
        mode = _realtime.tool_output_for(getattr(rt, "model", "") or "")
        call_id = ev.get("call_id")
        if (mode is None or not call_id or self._closed
                or not hasattr(rt, "answer_tool_call")
                or getattr(rt, "ws", None) is None):
            return
        output = _realtime.TOOL_CALL_CONTINUES
        try:
            sent = await rt.answer_tool_call(call_id, output)
        except Exception as exc:  # noqa: BLE001 - the session stands
            self.session.store.event(
                "voice_error", where="tool_call_output", agent_id=agent_id,
                message=redact_key(str(exc)))
            return
        if not sent:
            return
        reply = ask_reply and mode == "request"
        self.session.store.event(
            "tool_call_answered", name=ev.get("name"), call_id=call_id,
            reason=reason, agent_id=agent_id, segment=self.segment,
            output=output, reply_requested=reply,
        )
        if reply:
            task = asyncio.ensure_future(
                self._reply_after_held_call(rt, time.time()))
            self._held_call_tasks.add(task)
            task.add_done_callback(self._held_call_tasks.discard)

    async def _reply_after_held_call(self, rt, held_at: float) -> None:
        """Ask the 1:1 actor to go on speaking after a held call, once the
        reply that made the call is over (a response.create during it is
        refused on gpt).

        Not asked when anything else has spoken for the participant's turn
        by then: they started talking, a commit went out after the call
        (that commit's reply answers them), a reply is in flight, the session
        changed, or a held call already drew one reply since the
        participant's last commit (a character that calls the tool again in
        that reply is answered but not asked again, so the two cannot loop).
        Each outcome is written as held_call_reply."""
        deadline = time.time() + 15.0
        while (not self._closed and time.time() < deadline
               and (getattr(rt, "responding", False) or self._speaking)):
            await asyncio.sleep(0.05)
        last_commit = getattr(rt, "last_commit_at", 0.0)
        last_commit = last_commit if isinstance(last_commit, (int, float)) else 0.0
        why = None
        if self._closed or rt is not self.rt or getattr(rt, "ws", None) is None:
            why = "session_gone"
        elif self._advancing or self._transitioning:
            why = "transition"
        elif self.vad.speaking or self._turn_end_pending_ms is not None:
            why = "participant_speaking"
        elif last_commit > held_at:
            why = "participant_turn"
        elif getattr(rt, "responding", False) or self._speaking:
            why = "reply_in_flight"
        elif self._held_call_reply_at > last_commit:
            why = "already_asked"
        fields = dict(agent_id=self.agent_id, segment=self.segment,
                      interaction=self._interaction_id())
        if why is not None:
            self.session.store.event("held_call_reply", requested=False,
                                     skipped=why, **fields)
            return
        self._held_call_reply_at = time.time()
        with trace_context(rt, "held_call"):
            await rt.request_response()
        self.session.store.event("held_call_reply", requested=True, **fields)

    async def _announce_clock(self) -> None:
        """The encounter clock, to the page on every link type (issue #34).

        The page read its floor, wrap and stop from the run (runs.view), so a
        direct researcher link or a changed ENCOUNTER_* ran on the page's
        built-in numbers; and its timer starts when Start is pressed, a
        connect earlier than this clock, so End could unlock a second or two
        before the server's floor. `elapsed_s` lets it line its timer up."""
        from .storage import encounter_timing
        timing = encounter_timing()
        if self._no_minimum():
            timing.update(min_seconds=0, no_minimum=True)
        await self._send({"type": "encounter_clock", **timing,
                          "elapsed_s": round(self._encounter_elapsed(), 3)})

    async def _encounter_clock_tick(self) -> bool:
        """The encounter clock on its own tick (the silence watchdog's), not
        only at a finished turn: the participant is told at the floor that
        they may move on (move_on_open, once), the wrap warning goes out at
        ENCOUNTER_WRAP_SECONDS and the encounter completes at
        ENCOUNTER_MAX_SECONDS even when nobody is speaking (s_1790278762: a
        silent last interaction had no upper bound on a direct link). True
        when the encounter was completed here."""
        from .storage import encounter_timing
        if self._closed:
            return False
        elapsed = self._encounter_elapsed()
        if not self._move_on_noted and not self._no_minimum() and self._floor_open():
            self._move_on_noted = True
            self.session.store.event(
                "move_on_open", elapsed_s=round(elapsed, 1),
                floor_elapsed_s=round(self._floor_elapsed(), 1),
                interaction=self._interaction_id(), segment=self.segment,
            )
            await self._send({"type": "move_on_open"})
        return await self._at_ceiling()

    async def _at_ceiling(self) -> bool:
        """Wrap at ENCOUNTER_WRAP_SECONDS, complete at ENCOUNTER_MAX_SECONDS.

        Returns True when the encounter has been completed here. The wrap is
        recorded and sent to the page, which shows the participant that the
        conversation is about to end; on the configured Gemini family a
        mid-session direction does not reach the actor (README, "What the
        participant hears"), so the record says the wrap was *called* and the
        hard stop is what guarantees the ceiling. Reached from every finished
        turn (_maybe_advance) and from the clock's own tick, so the page is
        sent encounter_complete once.
        """
        from .storage import encounter_timing
        t = encounter_timing()
        elapsed = self._encounter_elapsed()
        if elapsed >= t["max_seconds"]:
            if not self._ceiling_noted:
                self._ceiling_noted = True
                self.session.store.event(
                    "ceiling_reached", elapsed_s=round(elapsed, 1),
                    interaction=self._interaction_id(),
                    segment=self.segment,
                )
                await self._send({"type": "encounter_complete", "reason": "ceiling"})
            return True
        if elapsed >= t["wrap_seconds"] and not self._wrap_noted:
            self._wrap_noted = True
            self.session.store.event(
                "ceiling_wrap", elapsed_s=round(elapsed, 1),
                interaction=self._interaction_id(),
            )
            await self._send({"type": "wrap_up",
                              "seconds_left": round(t["max_seconds"] - elapsed)})
        return False

    async def _maybe_advance(self) -> None:
        """Move on once this interaction's planted beats are spent.

        The actor's end_conversation tool is the intended signal, but a
        character in the middle of a natural conversation rarely calls it, an
        encounter would then stall in interaction 1 and never reach the
        counterpart, which is where most of the scoring lives. So the runner
        also advances on its own once every trigger has fired and the
        conversation has run a couple more turns past the last one.
        """
        # The hard stop outranks everything below: at ENCOUNTER_MAX_SECONDS the
        # encounter completes whether or not beats remain.
        if await self._at_ceiling():
            return

        # A timeboxed interaction (S1's two minutes with the instigating
        # colleague) ends on the clock: the first turn to finish past the
        # mark gets the closing-line brief, the turn that speaks it moves the
        # encounter on. Beats still unfired are written down as unreached
        # rather than performed late in the wrong scene.
        tb = self._timebox_seconds()
        if tb is not None and not self.is_group() and not self._is_last_segment():
            # From the participant's first line in this conversation, not
            # from the banner (pipeline 2026-09-28b; _timebox_elapsed).
            elapsed = self._timebox_elapsed()
            if elapsed >= tb:
                if not self._handoff_briefed:
                    await self._brief_handoff(elapsed)
                    return
                if (self._pending_direction or {}).get("source") == "handoff":
                    # Briefed, and no reply has taken the note yet: the
                    # closing line has not been spoken, so this is the end of
                    # some EARLIER reply (P6 review). Since 24a the watchdog
                    # can brief and probe the closing line while a previous
                    # reply's finalize is still in _steer, and that finalize
                    # then advanced the encounter over the closing line. The
                    # reply that speaks it takes the note (_take_direction, at
                    # its finalize) and advances here.
                    return
                self.session.store.event(
                    "interaction_timeboxed",
                    interaction=self._interaction_id(),
                    turns=self._turns_this_interaction,
                    seconds=round(elapsed, 1),
                    unreached_triggers=[t.get("id") for t in
                                        self._triggers()[self._trigger_idx:]],
                )
                self._turns_this_interaction = 0
                if not await self._advance_segment():
                    await self._send({"type": "encounter_complete"})
                return

        if self._next_trigger() is not None:
            return  # beats remain in this interaction

        # An encounter is meant to run 7-12 minutes across its interactions, so
        # firing the last planted trigger is a floor, not a finish line. Hold
        # the scene open until it has had both enough turns and enough time,
        # otherwise a scenario with one planted beat ends after three exchanges
        # and there is nothing for a rater to score.
        min_turns = int(os.getenv("INTERACTION_MIN_TURNS", "8"))
        min_seconds = float(os.getenv("INTERACTION_MIN_SECONDS", "180"))
        elapsed = time.time() - self._interaction_started_at
        if self._turns_this_interaction < max(min_turns, len(self._triggers()) + 2):
            return
        if elapsed < min_seconds:
            return
        # The last interaction is never ended by this: it stays open until the
        # participant moves on (from the floor) or the ceiling, however spent
        # its beats are (the end policy of 2026-09-28; see _hold_to_ceiling).
        # Between interactions this advances exactly as before.
        if await self._hold_to_ceiling("auto_advance"):
            return

        self.session.store.event(
            "interaction_complete",
            interaction=self._interaction_id(),
            turns=self._turns_this_interaction,
            seconds=round(elapsed, 1),
        )
        self._turns_this_interaction = 0
        if not await self._advance_segment():
            await self._send({"type": "encounter_complete"})

    def _on_finalize_done(self, task: asyncio.Task) -> None:
        """Retrieve a finalize task's result so its exceptions are not lost.

        _finalize_turn's finally block chains _steer -> _maybe_advance ->
        _advance_segment -> _switch_character; a gateway hiccup in there would
        otherwise raise into an untracked task and vanish. Log it instead. The
        room's _finalize_member_async runs through here for the same reason,
        since it writes the transcript and releases the floor."""
        try:
            self._finalize_tasks.remove(task)
        except ValueError:
            pass
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.session.store.event(
                "voice_error", where="finalize_turn", message=redact_key(str(exc))
            )
            self._encounter_event_soon(
                "voice_error", detail=f"finalize_turn: {exc}", severity="error"
            )

    async def _finalize_turn(self, agent_id: str, agent, rt,
                             buf: List[str], direction: Optional[dict],
                             *, interrupted: bool = False, stop=None,
                             settled=None, audio_bytes: int = 0,
                             audio_unterminated: bool = False,
                             retried: bool = False,
                             reply_end: Optional[dict] = None,
                             cut_response_id: Optional[str] = None) -> None:
        """Close out an agent turn once its transcript has settled.

        response.done can arrive before the transcript events that belong to the
        same reply. Finalising immediately produced turns with audio and no
        text, which are unscoreable and, because the old code skipped empty
        turns, vanished from the record entirely. So wait briefly for text, and
        if it truly never comes, still record the turn and mark it, so a gap is
        visible to verify_record instead of silently absent.

        agent_id/agent/rt, `buf` and `direction` are ALL snapshotted at spawn
        time. Reading self.* at completion attributed this turn to the NEXT
        character if the participant advanced during the grace wait, let the
        grace loop consume the next reply's transcript as though it were this
        one's, and paired this line with the next turn's stage direction while
        that next turn logged itself as unsteered. The caller detaches both the
        buffer and the direction slot from the runner before spawning, so this
        turn can only ever see its own.

        `interrupted` marks a reply that was cut off rather than finished, and
        it now has two sources. The participant talking over it is one:
        _client_to_model cancels the response and passes the flag. The gateway
        abandoning it mid-sentence — a stall, an `error` frame, a dead socket —
        is the other, and arrives on the synthetic response_done the bridge
        emits for exactly that (see server/voice/realtime.py); _pump carries it
        through. Either way the turn still happened, so it is recorded with
        whatever it managed to say and flagged, rather than left out of the
        transcript while its audio stays in the WAV. A rater comparing a stage
        direction to the line it produced has to be able to tell a truncated
        delivery from a bad one.

        `stop` is this turn's settling gate, handed over by _take_turn_buffer.
        _pump sets it the moment a new reply's audio arrives, which ends the
        grace early: waiting past that point cannot recover this turn's
        transcript and can only capture the next reply's.

        `settled` comes from the same place and is the opposite signal: the
        gateway's own end-of-transcript event has landed, so the text is
        complete and the grace has nothing left to wait out. Without it every
        turn paid ~1.1 s inferring from silence what the gateway had already
        said outright, and the participant sat through that second before
        assistant_done cleared the "still speaking" cue.
        """
        # Whether this reply is a turn at all is settled at the spawn site,
        # which latches _speaking down before handing the buffer over, exactly
        # as _pump_member latches state["announced"]. A guard here on shared
        # runner state cannot tell a duplicate response.done for a closed reply
        # from a genuinely new reply that started during a grace wait, and it
        # used to silently discard the second one.
        grace = float(os.getenv("TRANSCRIPT_GRACE_SECONDS", "3"))
        text = ""   # bound before the try, so the finally can always report
        try:
            if interrupted:
                # A cancelled response may never emit the transcript events a
                # completed one does (see RealtimeVoiceSession.cancel_response),
                # so the full grace would usually be spent waiting for text that
                # is not coming — and every second of it widens the window in
                # which this turn's closing re-brief can collide with the next
                # turn's. Take what has arrived, briefly.
                grace = min(grace, 1.0)
            await _await_transcript(buf, grace, stop=stop, settled=settled)

            text = _clean_agent_text("".join(buf))
            if interrupted and not text:
                # A barge-in before any transcript of this reply arrived.
                text = _clean_agent_text(self._text_from_cancelled_output(
                    agent_id, text, cut_response_id,
                    turn_audio.audio_ms(audio_bytes)))
            # The character has answered: whatever line was replayed into
            # this session has been heard, so it must not be replayed again
            # on a later reconnect. (Only a 1:1 finalize reaches here; room
            # members never replay.)
            if text and rt is self.rt and getattr(self, "_replay_pending", False):
                self._replay_pcm.clear()
                self._replay_pending = False
            buf.clear()
            # The same two strips the group path applies. Seen live in the
            # S3A one-on-ones (2026-09-17): Jordan opening with "(The meeting
            # has ended. Alex and Casey have left...)" and Casey captioned
            # "(The user hasn't spoken yet, I should wait for their response.)".
            before_narration = _strip_context_echo(text, [])
            text = _strip_narration(before_narration)
            if before_narration and not text:
                self.session.store.event("stage_direction_output",
                                         agent_id=agent_id, text=before_narration)
            # Taken here, not beside assistant_turn, because the deferral
            # rule and heard_text below both depend on it.
            delivered_ms = turn_audio.audio_ms(audio_bytes)
            deferral = False
            if _is_deferral(text):
                deferral = _keep_deferral(delivered_ms)
                self.session.store.event("deferral_output", agent_id=agent_id,
                                         text=text, audio_ms=delivered_ms,
                                         kept=deferral)
                if not deferral:
                    text = ""
            text, retry_head = self._retry_head_if_empty(agent_id, text, retried)
            # See _instructions: the note is spent once the actor has spoken
            # under it, and the _steer() re-brief in this method's finally is
            # the first brief that should go out without it. The framing note
            # (_fold_opening) is a first-reply note and is spent the same way.
            self._scene_note = ""
            if self._opening_agent in (None, agent_id):
                self._opening_note = ""
                self._opening_agent = None
            # Measure the idle window from the end of the agent's reply, not the
            # participant's last utterance, so the watchdog does not probe the
            # instant the agent stops talking.
            self._last_activity = time.time()
            missing = not text

            self._turn_index += 1
            self._turns_this_interaction += 1

            if text:
                self.session.append_agent(agent_id, text)
                self._recent_agent_texts = (
                    self._recent_agent_texts + [(time.time(), agent_id, text)]
                )[-6:]
                await self.session.broadcast({
                    "type": "transcript",
                    "role": "assistant",
                    "agent_id": agent_id,
                    "text": text,
                })
            else:
                self.session.store.event(
                    "transcript_missing", agent_id=agent_id, segment=self.segment
                )
                # Same gap as the room's finalizer: the transcript broadcast is
                # in the `if text` arm, so a silent turn reached the console as
                # nothing whatsoever. Silence has to be legible as a fault.
                await self._encounter_event(
                    "transcript_missing", agent_id=agent_id,
                    detail="the character spoke and no transcript arrived",
                )

            # A direction belongs to the character it was written for. In 1:1
            # that is normally the speaker, but a refused character switch or a
            # brief issued for the incoming character can leave a mismatch, and
            # encounter_record keys the pairing on the ACTOR and drops
            # direction.agent_id — so a mismatch would reach the rater packet as
            # this actor's line carrying somebody else's beat and ESCI items.
            if direction and direction.get("agent_id") not in (None, agent_id):
                self.session.store.event(
                    "steering_pair_unmatched",
                    trigger_id=direction.get("trigger_id"),
                    direction_agent_id=direction.get("agent_id"),
                    actor_agent_id=agent_id,
                    segment=self.segment,
                )
                direction = None
            cap_cut = _reply_end(reply_end)["cap_truncated"]
            # A retry head's audio was the earlier attempt's, so it gets no
            # estimate from this turn's bytes.
            heard = ({} if retry_head else self._heard_fields(
                agent_id, text, delivered_ms, interrupted=interrupted,
                cap_truncated=cap_cut))
            self.session.store.event(
                "steering_pair",
                # The 1:1 half of the same gap; see _finalize_member_inner.
                segment=self.segment,
                interaction=self._interaction_id(),
                direction=direction,
                actor={
                    "agent_id": agent_id,
                    "text": text,
                    "voice": getattr(rt, "voice", None),
                    "transcript_missing": missing,
                    # Recording the turn is only half of it: a barge-in turn is
                    # a fragment of what the actor was briefed to say, and a
                    # rater comparing the direction to the line has to be able
                    # to tell a truncated delivery from a bad one.
                    "interrupted": interrupted,
                    # The same question from the other side: the reply cap
                    # ended this line, not the actor (see _reply_end).
                    "cap_truncated": cap_cut,
                    # Roughly what of `text` was heard, on those two kinds of
                    # turn (see _heard_fields); None on every other turn.
                    "heard_text": heard.get("heard_text"),
                    # A spoken deferral kept in the record (_keep_deferral).
                    "deferral": deferral,
                },
                participant=self._last_user_text,
                # See _finalize_member_inner.
                participant_low_confidence=self._last_user_low_confidence,
                page_turn=_timer(self).turn_of(agent_id),
            )

            latency = (
                round(time.time() - self._turn_started_at, 3)
                if self._turn_started_at else None
            )
            self.session.store.event(
                "assistant_turn", agent_id=agent_id, text=text,
                latency_s=latency, segment=self.segment, transcript_missing=missing,
                interrupted=interrupted, retry_head=retry_head,
                # How much of this line the participant was actually SENT. See
                # server/voice/turn_audio.py: without it, a turn delivered as
                # half a sentence is indistinguishable in every channel this
                # study records from one delivered whole.
                audio_ms=delivered_ms,
                # cap_truncated, response_status, status_reason, output_items,
                # output_tokens; see _reply_end.
                **_reply_end(reply_end),
                # generated_text / heard_text / heard_estimate on an
                # interrupted or cap-cut turn; see _heard_fields.
                **heard,
                deferral=deferral,
            )
            if not retry_head:
                self._note_speech_rate(agent_id, text, delivered_ms,
                                       interrupted=interrupted,
                                       cap_truncated=cap_cut)
            if not interrupted:
                self._note_audio_shortfall(agent_id, text, delivered_ms,
                                           audio_unterminated)
            if retried:
                self._note_retry_outcome(agent_id, text, delivered_ms,
                                         interrupted, audio_unterminated)
            await self._send({"type": "assistant_done", "agent_id": agent_id})
        finally:
            # This turn has stopped settling, so any transcript arriving from
            # here on belongs to whatever speaks next.
            if self._settling_text is buf:
                self._settling_text = None
                self._settling_late_from = None
                self._settling_stop = None
                self._settling_settled = None
            # Text that landed in the buffer between the read above and here is
            # in a list nobody will ever read again. Silently dropping it is how
            # the tail of a slow transcript disappeared with nothing in the
            # record marking the loss, so write it down: the turn is already
            # recorded, and this says what did not make it into it.
            if buf:
                self.session.store.event(
                    "transcript_late", agent_id=agent_id, segment=self.segment,
                    text="".join(buf), recorded_text=text,
                )
                buf.clear()
            # Released only now, so a group's next speaker cannot start while
            # this turn is still settling.
            self._response_done.set()
            # Not while the encounter is being torn down: run() waits these
            # tasks out so the turn is written, and steering or advancing on the
            # way out would re-brief and re-connect against a session that is
            # already closing.
            if not self._closed and not self.is_group():
                if (self._spoke_the_handoff(direction, interrupted)
                        and self._handoff_line_owed(direction, text)):
                    # Asked for under the closing-line note, and it did not
                    # hand over: the note is back and the line still owed, so
                    # this was an ordinary turn (_handoff_line_owed).
                    await self._steer()
                elif self._spoke_the_handoff(direction, interrupted):
                    # The closing line of a timeboxed conversation: its
                    # character is leaving, so there is nothing to steer, and
                    # the review (4 s as a rule, 16 s when the first try times
                    # out) only kept the participant with someone who had
                    # said goodbye. S1A sim 2026-11-28: the switch to Sam came
                    # 6.7 s after the last line ended, 0.7 s into the
                    # participant's next sentence, whose first words were lost
                    # and whose rest opened Sam's conversation. The encounter
                    # moves on when the line has finished PLAYING.
                    await self._until_line_played()
                else:
                    await self._steer()
                if not self._closed:
                    await self._maybe_advance()

    def _spoke_the_handoff(self, direction: Optional[dict],
                           interrupted: bool) -> bool:
        """Whether the 1:1 turn now closing was the timebox's closing line,
        said to its end (pipeline 2026-11-28a)."""
        return bool(direction and direction.get("source") == "handoff"
                    and not interrupted)

    # Words in a scenario's `handoff` text that say nothing about where the
    # next character is (_handoff_words).
    _HANDOFF_FILLER = frozenset((
        "right", "over", "there", "here", "just", "around", "standing",
        "still", "with", "from", "that", "this", "them", "they", "will",
        "have", "been", "down", "back", "near", "about", "know", "next",
        "waiting", "them",
    ))

    def _handoff_words(self) -> tuple:
        """(names, place words) a closing line is recognised by: the next
        interaction's character(s), and what this interaction's `handoff` says
        about where they are, the words after their name (S1A: Sam,
        "elevators"; S1B: Drew, "coffee", "machine"). No place words when the
        scenario gives no `handoff` text or it does not name them."""
        nxt = (self.interactions[self.segment + 1]
               if self.segment + 1 < len(self.interactions) else {})
        spec = nxt.get("agents") or nxt.get("agent")
        spec = [spec] if isinstance(spec, str) else (spec or [])
        by_id = {a.id: a for a in self.cast}
        names = [n for n in (_norm_speech(by_id[a].name).split()
                             for a in spec if a in by_id) if n]
        close = _norm_speech(str(self._interaction().get("handoff") or "")).split()
        place = set()
        for n in names:
            for i in range(len(close) - len(n) + 1):
                if close[i:i + len(n)] == n:
                    place |= {w for w in close[i + len(n):]
                              if len(w) >= 4 and w not in self._HANDOFF_FILLER}
        return names, place

    def _hands_over(self, text: str) -> bool:
        """Whether a line said under the closing-line note is a closing line:
        it names who the participant meets next and, where the scenario says
        where they are, says that too. The name alone is not enough in S1,
        where the character leaving talks about the next one all along."""
        names, place = self._handoff_words()
        if not names:
            return True
        tokens = _norm_speech(text).split()
        if not any(all(w in tokens for w in n) for n in names):
            return False
        if not place:
            return True

        def stem(w: str) -> str:
            return w[:-1] if len(w) > 4 and w.endswith("s") else w
        said = {stem(t) for t in tokens}
        return any(stem(w) in said for w in place)

    def _handoff_line_owed(self, direction: Optional[dict], text: str) -> bool:
        """True when the reply that took the closing-line note did not hand
        over, and the note has been put back for the next one (pipeline
        2026-11-28a). Only a reply to something the participant said: a line
        the watchdog asked for in their silence (_handoff_probed) has nothing
        else to answer and counts as it is. And once per hand-off: a second
        reply under the note counts whatever it says, so the encounter cannot
        be held in the scene.

        S1A sim 2026-11-28, s_1795908287_1260bb: the note was in Riley's brief
        1.3 s before the reply was asked for; she answered "could you explain
        the situation a bit more in detail?" and stopped, that reply counted
        as the closing line, and Sam arrived with no goodbye. With the note
        back, _maybe_advance stays, the next reply is still asked for under
        it, and if the participant is quiet the watchdog asks for the line
        (_proactive_handoff)."""
        if (not direction or self._handoff_rearmed or self._handoff_probed
                or self._closed
                or direction.get("interaction") != self._interaction_id()
                or self._pending_direction is not None
                or self._hands_over(text)):
            return False
        self._handoff_rearmed = True
        self._pending_direction = direction
        self.session.store.event(
            "handoff_line_not_said", interaction=self._interaction_id(),
            segment=self.segment, agent_id=direction.get("agent_id"),
            reason="reply_did_not_hand_over")
        return True

    async def _until_line_played(self, limit: float = 30.0) -> None:
        """Wait for the line just sent to the page to finish playing there
        (_play_cursor), so the next character does not arrive over it. Ends
        early when the encounter closes or the participant cuts the line (a
        barge-in pulls the cursor back to now)."""
        deadline = time.time() + limit
        while not self._closed:
            left = min((getattr(self, "_play_cursor", 0.0) or 0.0),
                       deadline) - time.time()
            if left <= 0:
                return
            await asyncio.sleep(min(left, 0.1))

    def _take_turn_audio(self) -> int:
        """Detach the byte count of the audio this closing 1:1 turn delivered.

        Taken at the same instant as the buffer and for the same reason: the
        next reply's first chunk can arrive while this turn is still settling,
        and a counter read at the end of the grace would be that reply's.
        Separate from _take_turn_buffer only because that method's three-value
        return is a shape the tests already hold.
        """
        n, self._turn_audio_bytes = self._turn_audio_bytes, 0
        return n

    def _take_turn_buffer(self):
        """Detach the closing 1:1 turn's transcript buffer and its settling gates.

        Returns (buf, stop, settled). The finalize task keeps the list it is
        handed; the runner gets a fresh one for whatever speaks next. This is the same
        per-reply fencing _pump_member has always had with its per-pump `buf`,
        and its absence here is what let one shared list carry two replies'
        words into a single recorded turn.

        The detached buffer stays reachable as _settling_text, because the
        gateway can deliver a reply's transcript AFTER its response.done — that
        is the whole reason the grace period exists — and those late deltas
        belong to the turn that is settling, not to the next one. Audio is what
        marks a genuinely new reply; text alone, arriving while the previous
        turn is still settling, does not — and _pump's agent_audio branch is
        where that rule is now actually applied, by setting `stop` and taking
        the provisional late text back. Before it did, this docstring described
        an intent the code did not implement: EVERY transcript event reached the
        settling buffer while _speaking was False, so a new reply's opening
        sentence — deltas arrive before audio, as _pump says a few lines up —
        was recorded as the PREVIOUS turn's line.
        """
        buf, self._agent_text = self._agent_text, []
        self._settling_text = buf
        self._settling_late_from = None
        self._settling_stop = asyncio.Event()
        # Carried across from the speaking turn: the gateway's whole-line event
        # normally arrives BEFORE response.done, which is before this gate
        # exists, and a transcript already declared complete must not then be
        # waited out for a full quiet window (see _await_transcript).
        self._settling_settled = asyncio.Event()
        if self._agent_line_settled:
            self._settling_settled.set()
        self._agent_line_settled = False
        return buf, self._settling_stop, self._settling_settled

    def _take_direction(self) -> Optional[dict]:
        """Detach the pending stage direction for the turn now closing.

        Not a hand-off note that was delivered while this very reply was
        already in flight (_brief_handoff): that note stays pending for the
        reply that is asked for under it, the next line or the watchdog's
        (_proactive_handoff), and this turn is recorded unsteered, as it was."""
        pending = self._pending_direction
        if (pending is not None and pending.get("source") == "handoff"
                and getattr(self, "_handoff_reply_in_flight", False)):
            self._handoff_reply_in_flight = False
            self.session.store.event(
                "handoff_note_kept", interaction=self._interaction_id(),
                segment=self.segment, agent_id=pending.get("agent_id"),
                reason="reply_in_flight_when_briefed")
            return None
        direction, self._pending_direction = self._pending_direction, None
        return direction

    def _spawn_finalize(self, coro) -> None:
        """Run a finalize off the pump, tracked so run() can wait it out and
        _on_finalize_done can retrieve its exceptions."""
        task = asyncio.ensure_future(coro)
        self._finalize_tasks.append(task)
        task.add_done_callback(self._on_finalize_done)

    async def _transcript_target(self, *, whole_line: bool = False) -> List[str]:
        """Which buffer this transcript event belongs to.

        A reply whose transcript is still arriving after its own response.done
        is not a new turn, and treating it as one split one reply into two
        recorded turns and announced the speaker twice. While a turn is settling
        its text keeps going to that turn; anything else opens (and announces) a
        new one.

        But "while a turn is settling" cannot be the whole rule, because the
        next reply's deltas arrive during exactly that window and are, in
        isolation, indistinguishable from this one's late ones. So text that
        lands here after response.done is only PROVISIONALLY the settling turn's:
        _settling_late_from remembers where it starts, and _pump's agent_audio
        branch — audio being the one event that can only belong to a live reply
        — hands it back to the new turn if a new reply turns out to be what
        produced it. Without that, reply B's opening sentence was recorded as
        reply A's line, reply B kept only its tail, and neither was flagged.

        The gateway's whole-line `agent_transcript` is not provisional: it is
        the end of a transcript stream, so it settles the buffer rather than
        adding to it (see _pump), and any provisional marker into the old
        contents goes with it.
        """
        if not self._speaking and self._settling_text is not None:
            if whole_line:
                self._settling_late_from = None
            elif self._settling_late_from is None:
                self._settling_late_from = len(self._settling_text)
            return self._settling_text
        await self._begin_agent_turn()
        return self._agent_text

    def _end_settling(self) -> List[str]:
        """Close the settling turn's window and give back its provisional text.

        Called when a new reply demonstrably starts. Returns the late deltas
        that were parked in the settling buffer on the assumption they were its
        own; they belong to the reply now starting instead. Synchronous on
        purpose — it runs between the arrival of the new reply's first audio
        chunk and anything that could await, so no third event can slip in
        between the decision and the move.
        """
        buf = self._settling_text
        if buf is None:
            return []
        late: List[str] = []
        if self._settling_late_from is not None:
            late = buf[self._settling_late_from:]
            del buf[self._settling_late_from:]
        if self._settling_stop is not None:
            # Ends _await_transcript now. The settling turn's transcript is not
            # coming; anything still to arrive on this stream is the new reply's.
            self._settling_stop.set()
        self._settling_text = None
        self._settling_late_from = None
        self._settling_stop = None
        self._settling_settled = None
        return late

    async def _begin_agent_turn(self) -> None:
        """Announce the speaker once per turn, on the first event of any kind."""
        if self._speaking:
            return
        self._speaking = True
        # When this reply began, so a participant turn withdrawn after it
        # can tell whether it was answered already (see _withdraw_reply).
        self._agent_turn_began_at = time.time()
        # A reply starts on a buffer of its own, so nothing a previous turn left
        # behind can be read as part of this one — and on no claim that its
        # transcript is complete, or the first grace wait of this turn would
        # return on the PREVIOUS turn's end-of-transcript event.
        self._agent_text = []
        self._turn_audio_bytes = 0
        self._turn_audio_heard = False
        self._agent_line_settled = False
        await self._send({
            "type": "assistant_started",
            "agent_id": self.agent_id,
            "agent_name": self.agent.name,
        })

    async def _brief_next_beat(self, *, probing: bool) -> None:
        """Re-brief the actor with the next planted trigger, and record it.

        The beat is spent only once the brief has actually left. It used to be
        spent first — _fire_trigger writes the append-only trigger_fired line,
        appends to _fired and advances _trigger_idx — and only then transmitted,
        so a session.update that raised on a dropped socket left a claim
        standing that the participant had faced a scored beat they never faced.
        verify_record counts trigger_fired (net of retractions) as coverage, and
        that count is what decides whether an encounter reached its scored
        moments, so an inflated one certifies an encounter as scoreable on a
        beat nobody delivered. Firing after the send needs no retraction: there
        is no claim to withdraw.

        Reading the beat, sending it and spending it is ONE unit of work, held
        under _brief_lock — which used to cover only the session.update. This
        method has two callers in different tasks, _client_to_model when the
        participant's turn ends and _silence_watchdog when it does not, and
        nothing serialised the read against the fire. With the brief on the wire
        and the fire after it, both callers could hold the same trigger and both
        fire it: two trigger_fired rows for one beat, at indices N and N+1, the
        id twice in _fired, _trigger_idx jumped by two — so coverage was
        inflated AND beat N+1 was never briefed, never delivered and never
        scored, with nothing in the record to show it had been skipped. The beat
        is therefore re-read inside the lock, where a beat the other caller has
        already spent is visible as the next one.
        """
        # Serialised against _steer's own re-brief as well: two session.updates
        # on one wire do not merge, the later simply replaces the earlier.
        async with self._brief_lock:
            if self._handoff_briefed:
                return  # the closing line is briefed; no beat goes in over it
            trigger = self._next_trigger() or (
                self._keep_going_trigger() if probing else None)
            if trigger is None:
                return
            direction = self._trigger_instruction(trigger, probing=probing)
            instructions = self._instructions() + self._director_note(direction)
            try:
                acked = await self._deliver_brief(self.rt, instructions)
            except Exception as exc:  # noqa: BLE001
                self.session.store.event(
                    "trigger_brief_failed",
                    trigger_id=trigger["id"],
                    interaction=self._interaction_id(),
                    segment=self.segment,
                    index=self._trigger_idx,
                    agent_id=self.agent_id,
                    probing=probing,
                    message=redact_key(str(exc)),
                )
                await self._encounter_event(
                    "trigger_brief_failed", agent_id=self.agent_id,
                    detail=f"beat {trigger['id']} was never briefed: {exc}",
                    severity="error",
                )
                return
            self._fire_trigger(trigger, probing=probing)
            self._pending_direction = {
                "acked": acked,
                "turn": self._turn_index,
                "segment": self.segment,
                "interaction": self._interaction_id(),
                "agent_id": self.agent_id,
                "agent_name": self.agent.name,
                "voice": getattr(self.rt, "voice", None),
                "stage_direction": direction,
                "trigger_id": trigger["id"],
                "esci": trigger.get("esci", []),
                "probing": probing,
                "instructions_sha256": hashlib.sha256(instructions.encode()).hexdigest()[:16],
                "director_model": (self.director.model if getattr(self, "director", None)
                                   else provenance()["text_model"]),
            }
            self.session.store.event("stage_direction", **self._pending_direction)

    async def _brief_member(self, agent_id: str, *, probing: bool = False) -> None:
        """Fold the next planted beat into one room member's brief.

        Called from _run_group_turn while the chosen speaker is between
        responses (its auto-fired reply already suppressed), so a group
        interaction actually fires its scored triggers instead of only advancing
        when the participant clicks 'move on'. The trigger is evaluated in the
        member's own context, because in a series a beat is bound to a
        particular character.

        Ownership in a group room is the CALLER's business, not this method's:
        both callers resolve _trigger_agent first, and reach here only with the
        member the beat is written for, with a beat that names nobody, or (in
        _probe_room) with a stand-in because the named character's session has
        died. This method spends whatever beat is next on whoever it is handed,
        so a caller that skips that check plants Dan's line in Priya's mouth.

        `probing` selects the beat's on_silence line instead of its cue, and is
        recorded on the steering pair so a rater can tell a probed response
        apart from a volunteered one. _probe_room passes it.

        The beat is spent only once the brief has actually left this process, for
        the reason _brief_next_beat spells out: a session.update that raised left
        trigger_fired standing for a beat nobody was ever told to perform, and
        the callers' retraction machinery could not help because it is gated on
        the floor grant, which is never reached when the brief itself throws.
        Once the brief HAS landed the beat is fired, and from there the grant
        failure is the callers' retraction to write.

        Serialising the read against the fire is also the CALLER's business here,
        for the reason _brief_next_beat had to take that pair under _brief_lock:
        two tasks that read _next_trigger() before either fires it both spend the
        same beat, which inflates coverage by one and skips the next beat
        entirely. Both callers today (_run_group_turn, _probe_room) hold
        self._floor across their whole brief-and-grant sequence, which is what
        makes that safe — a caller that reaches here without the floor
        reintroduces the double fire."""
        if self.room is None:
            return
        await RealtimeVoiceSessionRunner._settle_brief_reset(
            self, agent_id, by="brief_member")
        if self.room is None:
            return
        rt = self.room.session_for(agent_id)
        agent = next((a for a in self._resolve_agents() if a.id == agent_id), None)
        if rt is None or agent is None:
            return
        prev_agent, prev_id = self.agent, self.agent_id
        self.agent, self.agent_id = agent, agent_id
        try:
            trigger = self._next_trigger() or (
                self._keep_going_trigger() if probing else None)
            if trigger is None:
                return
            direction = self._trigger_instruction(trigger, probing=probing)
            instructions = self._instructions() + self._director_note(direction)
            try:
                acked = await self._deliver_brief(rt, instructions)
            except Exception as exc:  # noqa: BLE001
                self.session.store.event(
                    "trigger_brief_failed",
                    trigger_id=trigger["id"],
                    interaction=self._interaction_id(),
                    segment=self.segment,
                    index=self._trigger_idx,
                    agent_id=agent_id,
                    probing=probing,
                    message=redact_key(str(exc)),
                )
                await self._encounter_event(
                    "trigger_brief_failed", agent_id=agent_id,
                    detail=f"beat {trigger['id']} was never briefed: {exc}",
                    severity="error",
                )
                return
            self._fire_trigger(trigger, probing=probing)
            self._pending_direction = {
                "acked": acked,
                "turn": self._turn_index,
                "segment": self.segment,
                "interaction": self._interaction_id(),
                "agent_id": agent_id,
                "agent_name": agent.name,
                "voice": getattr(rt, "voice", None),
                "stage_direction": direction,
                "trigger_id": trigger["id"],
                "esci": trigger.get("esci", []),
                "probing": probing,
                "instructions_sha256": hashlib.sha256(instructions.encode()).hexdigest()[:16],
                "director_model": (self.director.model if getattr(self, "director", None)
                               else provenance()["text_model"]),
            }
            self.session.store.event("stage_direction", **self._pending_direction)
        finally:
            self.agent, self.agent_id = prev_agent, prev_id

    async def _direct_member(self, agent_id: str,
                             intent: str) -> Optional[bool]:
        """Carry the director's per-turn direction to one room member.

        THE GAP THIS FILLS. The director composes a one-line intent per
        speaker, every turn, for exactly this. In a room nothing carried it:
        _run_group_turn read `agent_id` out of each routed entry and dropped
        the rest, and `_speak_as` — the one function in this file that ever
        appended an intent to a brief — has no callers, which is why
        server/director.py's own docstring says the direction "existed in
        exactly one place, a local variable, for the length of one turn". The
        beat and persona re-briefs (_brief_member, rebrief) were already going
        out over the route that works; the per-turn intent was not going out at
        all. So this is deliberately not a new mechanism: it is the same
        session.update, through the same _deliver_brief, with the same
        three-valued honesty about whether it arrived.

        WHAT IT DOES ON THE CONFIGURED MODEL: nothing on the wire. `intent` is
        asked of the ROOM first, because the room is what knows which model its
        sessions were actually opened on, and on a family whose row says a
        mid-session session.update is not honoured (nto.gemini-live-2.5-flash:
        three frames, zero acks, an actor that went on ignoring the direction)
        this sends no frame at all. That is the close_participant_turn pattern
        and it is here for the same reason — an encounter on the configured
        model must cost exactly what it cost before this change, and the one
        thing worse than a direction that does not arrive is a session.update
        landing on a member mid-reply, which on that family is how a character
        goes silent for the rest of the encounter.

        Not sending is not the same as not reporting, and the difference is the
        whole value of the row. The direction is written to the record either
        way, carrying `delivered` — whether a frame was even attempted — beside
        the `acked` every brief already carries, and a family that cannot carry
        one goes through _report_unacked_steering, so the researcher's strip
        says this encounter is unsteered while it is still running. A silent
        skip would have made the configured model look identical to a model
        that delivers.

        Returns the ack (True/False/None) the way _deliver_brief does, or False
        where the family cannot carry a direction at all.
        """
        room = self.room
        if room is None or not intent:
            return None
        await RealtimeVoiceSessionRunner._settle_brief_reset(
            self, agent_id, by="direct_member")
        if self.room is not room:
            return None
        rt = room.session_for(agent_id)
        agent = next(
            (a for a in self._resolve_agents() if a.id == agent_id), None
        )
        if rt is None or agent is None:
            return None
        # Built in the member's own context (_instructions_for swaps the
        # runner's current character for the length of the call), so the
        # direction rides on that character's persona and not on whoever the
        # runner happens to be pointing at.
        instructions = self._instructions_for(agent) + self._director_note(intent)
        row = {
            "turn": self._turn_index,
            "segment": self.segment,
            "interaction": self._interaction_id(),
            "agent_id": agent_id,
            "agent_name": agent.name,
            "voice": getattr(rt, "voice", None),
            "stage_direction": intent,
            # No planted beat was spent for this: a per-turn intent is the
            # director's own reading of the turn, and an ESCI-scored beat is
            # not. Written as null rather than omitted so the two are
            # distinguishable in the record instead of merely different lengths.
            "trigger_id": None,
            "esci": [],
            "probing": False,
            "source": "director_intent",
            "instructions_sha256": hashlib.sha256(
                instructions.encode()).hexdigest()[:16],
            "director_model": (self.director.model if getattr(self, "director", None)
                               else provenance()["text_model"]),
        }
        if not room.steering_is_real:
            self.session.store.event(
                "stage_direction", acked=False, delivered=False, **row
            )
            await self._report_unacked_steering(
                agent_id=agent_id, model=room.model,
            )
            return False
        try:
            acked = await self._deliver_brief(rt, instructions)
        except Exception as exc:  # noqa: BLE001 - a dead member must not kill the turn
            # The same shape _brief_member uses for a brief that raised: the
            # direction did not land, and the turn goes on without it rather
            # than the room losing the speaker.
            self.session.store.event(
                "director_intent_failed", agent_id=agent_id,
                segment=self.segment, interaction=self._interaction_id(),
                intent=intent, message=redact_key(str(exc)),
            )
            return None
        # Paired with the turn this produces, exactly as a beat's direction is:
        # _finalize_member reads _pending_direction and writes the steering
        # pair, which is how a rater sees the line next to what was asked for.
        self._pending_direction = dict(row, acked=acked, delivered=True)
        self.session.store.event("stage_direction", **self._pending_direction)
        return acked

    def _drop_undelivered_intent(self, agent_id: str, reason: str) -> None:
        """Retract a per-turn direction whose speaker never got the floor.

        The same discipline the planted beats already have. A direction left
        pending is paired by _finalize_member with whichever turn finalises
        next, so a grant that failed after the brief went out would attach this
        turn's note to somebody else's line — and a rater comparing a direction
        to the reply it produced would be reading a pairing that never
        happened. Only ever drops a direction this method's own path put there:
        `source` is what tells a per-turn intent from a beat, and a beat has
        its own retraction beside its trigger_undelivered row.
        """
        pending = self._pending_direction or {}
        if pending.get("source") != "director_intent":
            return
        self._pending_direction = None
        self.session.store.event(
            "director_intent_undelivered", agent_id=agent_id,
            segment=self.segment, interaction=self._interaction_id(),
            intent=pending.get("stage_direction"), reason=reason,
        )

    # ── a spent direction leaves the member's brief (pipeline 2026-11-15a) ──
    def _spawn_brief_reset(self, agent, direction: dict) -> None:
        """Re-brief a room member with its plain instructions once the line
        a direction was for has been finalized (#216).

        A brief is a whole-session session.update, so a beat's, a probe's or
        a director intent's DIRECTOR NOTE stayed in the member's live brief
        after the line was spoken, until its next beat replaced it, and on
        the cascade the last session.update is the system prompt of every
        later reply. S3A's Jordan, Casey and Alex kept their t5-t7 notes for
        the rest of the meeting, S4A's Dan his t4 through the close, and the
        record logged those later lines with direction=None.

        Off the floor and off the critical path: spawned here, at finalize,
        while the floor holder's turn is still being closed, and not awaited.
        Every later brief or grant to the same member waits for it first
        (_settle_brief_reset), so it cannot land after, and replace, a newer
        direction, and cannot race a grant. Not for a line that produced no
        speech (empty_response never reaches finalize): that note stays for
        _rerequest_unheard_cut, as before."""
        room = getattr(self, "room", None)
        if room is None or getattr(self, "_closed", False):
            return
        rt = room.session_for(agent.id)
        if rt is None or agent.id in (getattr(self, "_member_rebuilds", None)
                                      or {}):
            # Gone, or being rebuilt: the new session is opened on the plain
            # brief (_rebuild_member), and a pending direction is redelivered
            # by _regrant_after_drop.
            return
        resets = getattr(self, "_brief_resets", None)
        if resets is None:
            resets = self._brief_resets = {}
        prior = resets.get(agent.id)
        task = asyncio.ensure_future(RealtimeVoiceSessionRunner._reset_member_brief(
            self, room, agent, rt, direction, prior))
        resets[agent.id] = task

        def done(t, aid=agent.id):
            if resets.get(aid) is t:
                resets.pop(aid, None)
            if not t.cancelled() and t.exception() is not None:
                self.session.store.event(
                    "brief_reset_failed", agent_id=aid, segment=self.segment,
                    reason="line_finalized",
                    message=redact_key(str(t.exception())))
        task.add_done_callback(done)

    async def _reset_member_brief(self, room, agent, rt, direction: dict,
                                  prior=None) -> None:
        """The reset itself; see _spawn_brief_reset. Written as brief_reset,
        with `delivered` (whether a frame went out) and `acked` as every
        brief carries them, and `skipped` naming why no frame went out."""
        if prior is not None and not prior.done():
            await asyncio.wait({prior})
        if (getattr(self, "_closed", False) or self.room is not room
                or room.session_for(agent.id) is not rt):
            return
        common = dict(
            agent_id=agent.id, agent_name=agent.name,
            trigger_id=direction.get("trigger_id"),
            source=direction.get("source"),
            probing=bool(direction.get("probing")),
            reason="line_finalized", turn=self._turn_index,
            segment=self.segment, interaction=self._interaction_id(),
        )
        pending = getattr(self, "_pending_direction", None) or {}
        skipped = None
        if pending.get("agent_id") == agent.id:
            # A newer direction is already this member's brief.
            skipped = "newer_direction"
        elif not getattr(room, "steering_is_real", True):
            # The family honours no mid-session update: the beat's brief did
            # not land either, and a frame here could land mid-reply.
            skipped = "steering_inert"
        elif getattr(rt, "responding", False):
            # Never a session.update to a member mid-response (it mutes the
            # member); its next brief replaces the note.
            skipped = "response_in_flight"
        if skipped is not None:
            self.session.store.event("brief_reset", acked=False,
                                     delivered=False, skipped=skipped,
                                     **common)
            return
        instructions = self._instructions_for(agent)
        try:
            acked = await self._deliver_brief(rt, instructions)
        except Exception as exc:  # noqa: BLE001 - a dead member must not kill a turn
            self.session.store.event("brief_reset_failed",
                                     message=redact_key(str(exc)), **common)
            return
        self.session.store.event(
            "brief_reset", acked=acked, delivered=True, skipped=None,
            instructions_sha256=hashlib.sha256(
                instructions.encode()).hexdigest()[:16],
            **common)

    async def _settle_brief_reset(self, agent_id: str, *, by: str) -> None:
        """Wait for a member's outstanding brief reset before anything else is
        sent to it or it is given the floor. Normally long done: it was
        spawned when its line was generated, seconds before that line has
        finished playing. A wait is written down (brief_reset_awaited)."""
        task = (getattr(self, "_brief_resets", None) or {}).get(agent_id)
        if task is None or task.done() or task is asyncio.current_task():
            return
        t0 = time.time()
        await asyncio.wait({task})
        self.session.store.event(
            "brief_reset_awaited", agent_id=agent_id, by=by,
            waited_s=round(time.time() - t0, 3), segment=self.segment)

    async def _silence_watchdog(self) -> None:
        """If the participant says nothing for a while, prompt the actor to
        probe. Research Note v3: avoidance must become scoreable behaviour, not
        missing data."""
        idle = _realtime.probe_after_seconds()
        # Looked at every PROBE_TICK_SECONDS (1 s), not every `idle`: sleeping
        # the whole window between looks fired a probe 12-24 s after its clock
        # started, depending on where in the sleep the clock had been reset.
        tick = _realtime.probe_tick_s()
        while not self._closed:
            await asyncio.sleep(tick)
            # The encounter clock rides on this tick (issue #34): the move-on
            # notice, the wrap warning and the stop do not wait for a turn to
            # finish. Returning ends run(), as the 1:1 pump's does when the
            # encounter completes.
            if await self._encounter_clock_tick():
                return
            # The turn cue's backstop (issue #49): an opening no frame marked,
            # such as a room turn that released the floor after its last line
            # had already played, or a page that never acked a play_end.
            await self._maybe_turn_open()
            if self._awaiting_participant:
                # The participant opens (pipeline 2026-09-28b): no probe and
                # no hand-off line, however long the silence. The page keeps
                # its own cue up instead.
                continue
            if self._closed or self._speaking or self.vad.speaking:
                continue
            if await self._proactive_handoff():
                continue
            if time.time() - self._quiet_since() < idle:
                continue
            if self.is_group():
                if self._floor.locked():
                    # A turn is being served; _probe_room would return at its
                    # first check. Not spawned at all, because a finished
                    # group-turn task clears _group_turn_waiting (see
                    # _on_group_turn_done), and at one look a second that
                    # would reopen the withdrawn-turn door once a second.
                    continue
                # The rule that still stands is: never session.update a room
                # member MID-STREAM. A mid-stream re-brief silently mutes the
                # session, which is what made every routed speaker time out.
                # _probe_room is not mid-stream: it takes the same floor lock a
                # normal group turn takes and re-briefs the chosen character
                # immediately before granting them the floor, the ordering
                # _brief_member + give_floor already rely on. Skipping the
                # probe here instead meant a participant who froze in S3/S4
                # produced a silent WAV and an empty transcript — missing data
                # where the study design wants scoreable avoidance, and every
                # on_silence line authored for a group trigger was dead text.
                trigger = self._next_probe_trigger()
                if trigger is None or not trigger.get("on_silence"):
                    continue
                # The idle clock is deliberately NOT reset here. _probe_room
                # can find the floor already held — by the opening turn, or by
                # a group turn still being served — and return having done
                # nothing at all. Resetting first would charge that no-op a
                # full PROBE_AFTER_SECONDS, so a probe that merely collided
                # with an in-flight turn was silently deferred instead of
                # retried on the next tick. _probe_room resets the clock itself
                # once it holds the floor and has a beat to deliver.
                #
                # Tracked, so an interaction change cancels the probe instead of
                # leaving it holding the floor into the next scene.
                self._spawn_group_turn(self._probe_room())
                continue
            trigger = self._next_probe_trigger()
            if trigger is None or not trigger.get("on_silence"):
                continue
            self._last_activity = time.time()
            await self._brief_next_beat(probing=True)
            await self._probe_commit()

    async def _proactive_handoff(self) -> bool:
        """THE PROACTIVE HAND-OFF (pipeline 2026-09-24a). True while a
        timeboxed 1:1 interaction's clock has run out and its closing line is
        still to be asked for, so the watchdog's other probes stand aside.

        The timebox used to be read only in _maybe_advance, at the end of a
        turn, so a participant who went quiet past two minutes was not handed
        on until they spoke again, and then only after PROBE_AFTER_SECONDS
        more (P5 S1A sim: nothing from 95 s to 145 s, handoff_briefed at
        155.7 s, the closing line at 172.6 s). Now, once the participant has
        been silent HANDOFF_IDLE_S on the probe's playback-aware clock with no
        reply in flight, the closing line is briefed here (if the end of a
        turn has not already done it) and the character is made to say it
        through the same pad-and-commit probe as before, whose pad transcript
        is suppressed as probe_pad. The turn that speaks it moves the
        encounter on in _maybe_advance, exactly as before. A probe the bridge
        refuses (a reply still in flight) is tried again on the next tick.
        One that kept the buffer (room noise over drop_voiced_ms) went out as
        the participant's turn: the closing line outlives that turn being
        suppressed (_withdraw_reply, issue #321)."""
        if (self.is_group() or self._handoff_probed
                or self._timebox_seconds() is None or self._is_last_segment()):
            return False
        elapsed = self._timebox_elapsed()
        if elapsed < self._timebox_seconds():
            return False
        rt = self.rt
        if (rt is None or self._turn_end_pending_ms is not None
                # A reply still being finalized (its _steer can take 11 s):
                # its _maybe_advance briefs the hand-off itself, and a brief
                # from here would race that finalize (P6 review).
                or self._finalize_tasks
                or getattr(rt, "responding", False)
                or getattr(rt, "autofire_active", False)
                or time.time() - self._quiet_since() < _realtime.handoff_idle_s()):
            return True
        if not self._handoff_briefed:
            await self._brief_handoff(elapsed)
            if not self._handoff_briefed:
                return True        # the brief failed; retried next tick
        if await self._probe_commit():
            self._last_activity = time.time()
            self._handoff_probed = True
            self.session.store.event(
                "handoff_probed", interaction=self._interaction_id(),
                segment=self.segment, agent_id=self.agent_id,
                seconds=round(elapsed, 1))
        return True

    def _quiet_since(self) -> float:
        """When the participant's silence began, for the watchdog: the later
        of their last activity and the moment the last reply sent to the page
        finishes PLAYING (_play_cursor), so a probe fires PROBE_AFTER_SECONDS
        after the room actually went quiet. _last_activity alone is stamped
        when a reply finishes generating, and the gateway delivers about 2.5x
        faster than it plays: an S4A participant had about 4 s of real
        silence before a 12 s probe (diag track4). PROBE_IDLE_FROM_PLAYBACK=0
        restores that clock."""
        if _realtime.probe_idle_from_playback():
            return max(self._last_activity, getattr(self, "_play_cursor", 0.0) or 0.0)
        return self._last_activity

    async def _probe_room(self) -> None:
        """Probe a silent participant inside a group room.

        The beat's own character does the probing where the beat names one
        (S3A's t1 is Alex's public challenge, so Alex presses); otherwise the
        floor rotates away from whoever spoke last, so the room does not become
        one person nagging.

        Runs under the same floor lock a normal group turn takes, which is what
        keeps the mid-stream prohibition intact: holding the floor means no
        member has a reply in flight, so the re-brief that carries the
        on_silence line lands between turns and immediately before that member
        is given the floor — the ordering _brief_member and give_floor already
        establish. A session.update to a member MID-response would still
        silently mute it; nothing here does that.
        """
        if self.room is None or self._closed:
            return
        if self._floor.locked():
            return  # a turn is already being served; the room is not silent
        async with self._floor:
            room = self.room
            if room is None or self._closed:
                return
            trigger = self._next_probe_trigger()
            if trigger is None or not trigger.get("on_silence"):
                return
            speaker = self._trigger_agent(trigger)
            if speaker in (getattr(self, "_member_rebuilds", None) or {}):
                # Its character is being rebuilt (pipeline 2026-10-14a): the
                # probe waits for it, a tick at a time, rather than handing
                # its beat to somebody else.
                return
            if speaker not in room.sessions:
                order = [a for a in self.agent_order() if a in room.sessions]
                if not order:
                    return
                speaker = next(
                    (a for a in order if a != self._last_group_speaker), order[0]
                )
            # Briefing has to come first — a session.update to a member
            # mid-response mutes it, so the beat can only be folded in while
            # the floor is ungranted — but briefing is also what SPENDS the
            # beat: _fire_trigger writes trigger_fired, appends to _fired and
            # advances _trigger_idx. Snapshot that, because the grant below can
            # still fail on a member whose session has died, and verify_record
            # counts trigger_fired events as coverage of the scenario's planted
            # beats. A probe nobody spoke must not be scored as one the
            # participant faced; an overstated record is the failure this
            # instrument cannot tolerate.
            spent_idx, spent_fired = self._trigger_idx, len(self._fired)
            await self._brief_member(speaker, probing=True)
            if self._closed or self.room is not room:
                return
            self._response_done.clear()
            self._floor_reply_began = False
            # See _grant: a drop reported before this grant is not its own.
            self._dropped_unanswered.pop(speaker, None)
            granted = await room.give_floor(speaker, **(
                {"probing": True} if getattr(room, "hearing", None) is not None else {}))
            self._note_grant(room)
            if granted is None:
                # The member's session went while it was being granted the
                # floor: once it is back, the probe is its again (pipeline
                # 2026-10-14a).
                granted = await self._regrant_after_drop(
                    room, speaker, why="grant_failed", probing=True)
                if self._closed or self.room is not room:
                    return
            if granted is None:
                # Same as the scene open: a failed grant leaves `speaking` set
                # to a member that is no longer in the room, which would mute
                # everyone else for the rest of the interaction.
                room.speaking = None
                if self._trigger_idx != spent_idx:
                    # Put the beat back so it is offered again, and retract the
                    # claim that it landed. The trigger_fired line _fire_trigger
                    # already wrote stays in the log — the log is append-only —
                    # so this event carries the same `index` to cancel it out;
                    # anything that counts trigger_fired as coverage has to net
                    # the two.
                    self.session.store.event(
                        "trigger_undelivered",
                        trigger_id=self._fired[-1] if self._fired else None,
                        interaction=self._interaction_id(),
                        segment=self.segment,
                        index=spent_idx,
                        agent_id=speaker,
                        probing=True,
                        reason="floor_grant_failed",
                    )
                    # A scored beat the participant never faced. Coverage is
                    # what decides whether this encounter is usable, so the
                    # researcher hears about it now rather than at analysis.
                    await self._encounter_event(
                        "trigger_undelivered", agent_id=speaker,
                        detail=f"probe beat {self._fired[-1] if self._fired else '?'} "
                               "was briefed and never spoken (floor_grant_failed)",
                        severity="error",
                    )
                    self._trigger_idx = spent_idx
                    del self._fired[spent_fired:]
                    # The direction was never spoken, so it must not be left
                    # pending and paired with whichever turn finalises next.
                    self._pending_direction = None
                # Retried after a full PROBE_AFTER_SECONDS, as it was when the
                # watchdog looked only that often; at a 1 s tick a member
                # whose grant keeps failing would be re-briefed every second.
                self._last_activity = time.time()
                return
            self._last_activity = time.time()
            regranted = False
            asked_after_held_end = False
            while True:
                try:
                    await asyncio.wait_for(self._response_done.wait(), timeout=45)
                except asyncio.TimeoutError:
                    self.session.store.event(
                        "group_turn_timeout", agent_id=speaker, probing=True
                    )
                    rt = room.session_for(speaker)
                    if rt is not None:
                        rt.clear_response_state()
                if self._closed or self.room is not room:
                    break
                if await self._held_end_left_floor_silent(speaker):
                    # The probe's whole reply was a held end_conversation call
                    # (S4A sim, 2026-11-28, 436.6 s: Dan's t4 probe was the
                    # call alone, the room stayed silent until the participant
                    # spoke 8 s later, and t4 was recorded as fired with no
                    # line). The silence the probe was sent to break is still
                    # there, so the member is asked once more, as a routed turn
                    # asks it (issue #181, _run_group_turn). A second call
                    # alone gives the beat back: nobody spoke it, and the next
                    # probe offers it again.
                    if not asked_after_held_end:
                        asked_after_held_end = True
                        # Granted as the probe itself was above, not through
                        # _grant: that ties the reply to the participant's
                        # last turn for turn_timing, and this answers none.
                        self._response_done.clear()
                        self._floor_reply_began = False
                        self._dropped_unanswered.pop(speaker, None)
                        again = await room.give_floor(speaker, **(
                            {"probing": True}
                            if getattr(room, "hearing", None) is not None else {}))
                        self._note_grant(room)
                        self.session.store.event(
                            "held_call_reply", requested=again is not None,
                            agent_id=speaker, segment=self.segment,
                            interaction=self._interaction_id(), room=True,
                            probing=True)
                        if self._closed or self.room is not room:
                            break
                        if again is not None:
                            granted = again
                            continue
                    self._dropped_unanswered.pop(speaker, None)
                    await self._give_beat_back(
                        speaker, spent_idx, spent_fired, probing=True,
                        reason="held_end_silent")
                    # A keep-going line has no beat to give back, and its
                    # direction must not pair with this member's next turn.
                    if (self._pending_direction or {}).get("agent_id") == speaker:
                        self._pending_direction = None
                    break
                if self._dropped_unanswered.get(speaker) is not granted:
                    # Nothing dropped, or a session this grant never went to.
                    self._dropped_unanswered.pop(speaker, None)
                    break
                # Its session went before any of the probe reached the page
                # (pipeline 2026-10-14a): asked again once it is back, once;
                # otherwise the beat goes back, as for a grant that failed.
                again = None if regranted else await self._regrant_after_drop(
                    room, speaker, why="dropped_unanswered", probing=True)
                if again is None:
                    self._dropped_unanswered.pop(speaker, None)
                    if not self._closed and self.room is room:
                        await self._give_beat_back(
                            speaker, spent_idx, spent_fired, probing=True,
                            reason="member_lost")
                    break
                granted, regranted = again, True
            if self.room is room:
                room.speaking = None
            self._last_activity = time.time()

    async def _speak_as(self, agent, intent: Optional[str] = None) -> None:
        """Give one character the floor: re-brief the session as them, with
        their own voice, then wait for their reply to finish."""
        self.agent = agent
        self.agent_id = agent.id
        # Through the same resolver as every other voice on this path, so a
        # character does not change voice between the room and this sequencer
        # and so this is not a third place an ElevenLabs id could get in.
        self.rt.voice = self._voice_of(agent)
        instructions = self._instructions()
        if intent:
            instructions += self._director_note(intent)
        acked = await self._deliver_brief(self.rt, instructions)

        # The steering log is part of the study record: what the director told
        # this actor, verbatim, before it spoke. Logged even when there is no
        # direction, so an unsteered turn is distinguishable from a lost one.
        self._pending_direction = {
            "acked": acked,
            "turn": self._turn_index,
            "segment": self.segment,
            "interaction": self._interaction_id(),
            "agent_id": agent.id,
            "agent_name": agent.name,
            "voice": self.rt.voice,
            "stage_direction": intent,
            "instructions_sha256": hashlib.sha256(instructions.encode()).hexdigest()[:16],
            "director_model": (self.director.model if getattr(self, "director", None)
                               else provenance()["text_model"]),
        }
        self.session.store.event("stage_direction", **self._pending_direction)

        # Wait for the previous character to finish before taking the floor,
        # the gateway allows only one active response per conversation, and a
        # dropped request would silently mute this speaker.
        if self.rt.responding:
            try:
                await asyncio.wait_for(self._response_done.wait(), timeout=20)
            except asyncio.TimeoutError:
                self.session.store.event("group_floor_stall", agent_id=agent.id)
                self.rt.clear_response_state()

        self._response_done.clear()
        # The gateway will not produce a second reply off an already-consumed
        # buffer, so hand it a brief silent frame to commit before asking the
        # next character to speak. Without this, every speaker after the first
        # simply never answers.
        await self.rt.send_audio(b"\x00" * 3200)
        await self.rt.commit_input()
        await self.rt.request_response()
        try:
            await asyncio.wait_for(self._response_done.wait(), timeout=45)
        except asyncio.TimeoutError:
            self.session.store.event("group_turn_timeout", agent_id=agent.id)
            self.rt.clear_response_state()

    async def _cancel_stale_holds(self) -> None:
        """The participant started a new utterance: every reply a non-floor
        member is still generating is a reaction to a colleague, now stale.

        Cancel it at the bridge rather than just dropping it. On the
        native-audio route a member whose response is still active when the
        participant speaks never fires a reply to the new turn: the speech is
        absorbed into the running response and the fallback request comes
        back empty. Cancelling frees the model for the participant's turn.
        """
        for aid, st in list(self._member_states.items()):
            if self.room is None or self.room.speaking == aid:
                continue
            # Never played, so never the character's (memory hygiene,
            # pipeline 2026-10-01a): named before the drop clears the hold.
            hold_rid = st.hold_id or getattr(st, "memory_rid", None)
            hold_text = st.held_text()
            if st.mode == "holding":
                st.drop("participant_speaking")
                st.mode = "discarding"
                rt = self.room.session_for(aid)
                if rt is not None:
                    try:
                        await rt.cancel_response()
                    except Exception:  # noqa: BLE001
                        pass
                self.session.store.event("hold_cancelled_participant_speaking", agent_id=aid)
                await _memory_forget(self, aid, hold_rid,
                                     why="participant_speaking", text=hold_text)
            elif st.mode == "held_done":
                st.drop("participant_speaking")
                await _memory_forget(self, aid, hold_rid,
                                     why="participant_speaking", text=hold_text)

    async def _rerequest_unheard_cut(self, room, arrivals: list,
                                     began: float) -> None:
        """Ask the floor holder again when a barge-in cut its reply before any
        of it was heard and the onset that cut it was no speech (pipeline
        2026-11-14a).

        The barge-in bar (VAD_BARGE_RMS for VAD_BARGE_MS) is loudness and
        duration, and a cough or a knock clears it; the transcript's verdict
        comes ~2 s later. S4A s_1794589855_4e0480 at 345.9 s and 354.8 s:
        Chris granted, cut 0.6-0.9 s later with nothing played
        (empty_response), the onset suppressed as [no speech], and the turn
        skipped; the participant had to ask twice and the second time a
        different member answered. Once, for the turn whose onset made the
        cut, only when every arrival is no_speech, nothing has been written or
        granted since, and the room is idle. A heard reply is not re-asked
        (it would repeat a line); real speech routes as before."""
        cut, self._unheard_cut = getattr(self, "_unheard_cut", None), None
        if not cut or cut.get("room") is not room or self.room is not room:
            return
        if (cut["onset"] < began or cut["turns"] != self._turn_index
                or not arrivals
                or any(a.get("reason") != "no_speech" for a in arrivals)):
            return
        aid = cut["agent_id"]
        if (room.speaking is not None or aid not in room.sessions
                or self._closed or getattr(self, "_advancing", False)
                or getattr(self, "_transitioning", False)):
            return
        self._response_done.clear()
        granted = await self._grant(aid)
        # trigger_id: the beat empty_response wrote stage_direction_unperformed
        # for, whose note the member still has, so the re-asked reply may
        # perform it; None when the cut reply carried no beat.
        self.session.store.event(
            "cut_reply_rerequested", agent_id=aid,
            requested=granted is not None, trigger_id=cut.get("trigger_id"),
            segment=self.segment,
            interaction=self._interaction_id(),
            since_cut_s=round(time.time() - cut["at"], 3))
        if granted is not None:
            try:
                await asyncio.wait_for(self._response_done.wait(), timeout=45)
            except asyncio.TimeoutError:
                self.session.store.event("group_turn_timeout", agent_id=aid,
                                         granted=True)
                granted.clear_response_state()
        if self.room is room and room.speaking == aid:
            room.speaking = None

    def _split_turn_continues(self) -> bool:
        """True when a barge-in is the participant resuming their own turn
        rather than interrupting a character: in a room, with the floor held
        by a reply granted after the participant's last commit, and their
        speech onset (speech_started, not the later barge confirmation)
        within ROOM_SPLIT_TURN_S of that commit."""
        room = getattr(self, "room", None)
        if room is None or not room.speaking:
            return False
        window = _realtime.room_split_turn_s()
        commit_at = getattr(self, "_participant_commit_at", 0.0) or 0.0
        granted_at = getattr(self, "_floor_granted_at", 0.0) or 0.0
        onset = getattr(self, "_speech_started_at", 0.0) or 0.0
        return (window > 0 and commit_at > 0 and granted_at >= commit_at
                and 0.0 <= onset - commit_at <= window)

    def _holder_audio_sent(self, agent_id) -> bool:
        """Whether any AUDIO of the floor holder's current reply has been sent
        to the page (#322). Not `announced`: on the cascade route a reply is
        announced on its first text, which arrives before its first audio
        (1.2 s in the session #322 was read from). The pump counts what it
        sends in its turn state's audio_bytes, the adopt path (_relay) in the
        member state's relayed_bytes (_grant zeroes it, so an earlier reply
        is not counted)."""
        entry = (getattr(self, "_member_turns", None) or {}).get(agent_id)
        state = (getattr(self, "_member_states", None) or {}).get(agent_id)
        return (bool(entry and entry[1].get("audio_bytes", 0) > 0)
                or (getattr(state, "relayed_bytes", 0) or 0) > 0)

    def _note_grant(self, room) -> None:
        """Write down a commit-only grant that had to ask after all (see
        GroupRoom.give_floor): the one response.create for that turn."""
        info = getattr(room, "last_grant", None)
        if isinstance(info, dict) and info.get("via") == "commit+create_fallback":
            self.session.store.event(
                "grant_fallback_create", agent_id=info.get("agent_id"),
                segment=self.segment, waited_s=info.get("waited_s"))

    async def _grant(self, agent_id: str, *, probing: bool = False):
        """Give a character the floor, preferring the reply it already made.

        Sets the floor, adopts a held/finished auto-fired reply if there is
        one, waits briefly for one to begin if not, and only then asks the
        bridge for a fresh reply (the old commit + create path).
        """
        if self.room is None:
            return None
        # A spent direction's reset goes out before the member is asked to
        # speak again (#216); normally long done by now.
        await RealtimeVoiceSessionRunner._settle_brief_reset(
            self, agent_id, by="grant")
        if self.room is None:
            return None
        # Any grant answers the room after the cut (_rerequest_unheard_cut).
        self._unheard_cut = None
        _timer(self).grant_sent(agent_id)
        self.room.speaking = agent_id
        # Nothing of this grant's reply has reached the page yet (_send).
        self._floor_reply_began = False
        # See _split_turn_continues: only a reply granted after the
        # participant's commit answers it.
        self._floor_granted_at = time.time()
        # #322: the member state still counts the bytes of its previous reply
        # until this one is announced; _holder_audio_sent must not read them.
        held = (getattr(self, "_member_states", None) or {}).get(agent_id)
        if held is not None:
            held.relayed_bytes = 0
        if await self.adopt_member(agent_id):
            return self.room.session_for(agent_id)
        rt = self.room.session_for(agent_id)
        wait = autofire_wait_for_model(rt.model if rt else "")
        deadline = time.time() + wait
        while time.time() < deadline:
            st = self._member_states.get(agent_id)
            if st is not None and st.mode in ("holding", "live"):
                if st.hold_started_at >= self._speech_started_at or st.mode == "live":
                    if st.mode == "holding":
                        await self.adopt_member(agent_id)
                    return self.room.session_for(agent_id)
            if rt is not None and rt.autofire_active and time.time() - rt._last_output_at < 10:
                # response.created arrived; its first audio is on the way.
                deadline = max(deadline, time.time() + 1.0)
            await asyncio.sleep(0.05)
        self.session.store.event("fresh_reply_requested", agent_id=agent_id)
        room = self.room
        # A drop of this member reported while the grant was being decided is
        # behind it: the grant below goes to whatever session the member has
        # now, rebuilt or not, so neither the floor's release nor the mark
        # for a grant to the session that went belongs to it (pipeline
        # 2026-10-14a).
        self._response_done.clear()
        (getattr(self, "_dropped_unanswered", None) or {}).pop(agent_id, None)
        (getattr(self, "_resume_dropped", None) or {}).pop(agent_id, None)
        kw = {}
        if getattr(room, "hearing", None) is not None:
            if probing:
                kw["probing"] = True
            elif agent_id in (getattr(self, "_cut_members", None) or ()):
                # Its own last line was cut off: it answers this one and does
                # not finish that one (pipeline 2026-11-28a).
                kw["after_cut"] = True
        granted = await room.give_floor(agent_id, **kw)
        self._note_grant(room)
        if kw.get("after_cut"):
            # On the record: which cue this reply was asked for under.
            self.session.store.event(
                "grant_after_cut", agent_id=agent_id, segment=self.segment,
                interaction=self._interaction_id(),
                sent=bool((getattr(room, "last_grant", None) or {}).get("after_cut")))
        return granted

    async def _run_group_turn(self, text_turn=None) -> None:  # noqa: C901
        """One participant turn in a group room: the director picks who speaks
        and in what order, then each character takes the floor in turn. The
        floor lock keeps a fast second participant turn from interleaving
        speakers mid-sequence."""
        # _transcripts_arrived as the turn ended (_on_turn_ended), read before
        # this task can wait on the floor; see the routing wait below. Taken
        # and spent, so a turn spawned any other way counts from now.
        hearing = getattr(self.room, "hearing", None)
        if text_turn is None:
            text_turn = hearing.pending_turn if hearing is not None else None
        arrived_at = getattr(self, "_turn_end_arrivals", None)
        if arrived_at is None:
            arrived_at = self._transcripts_arrived
        self._turn_end_arrivals = None
        # And when this turn's speech began, taken at the same moment (the
        # participant may be speaking again by the time the floor frees).
        speech_began = getattr(self, "_turn_end_speech_began", None)
        if speech_began is None:
            speech_began = getattr(self, "_speech_started_at", 0.0)
        self._turn_end_speech_began = None
        if self.room is None:
            return
        # asyncio.Lock queues waiters, so a turn spoken while another is being
        # served waits its turn instead of being dropped.
        async with self._floor:
            # Snapshot the room: this task can await up to 45 s, and if the
            # participant advances during that wait _close_room sets self.room =
            # None. Dereferencing self.room afterwards would crash this
            # background task with AttributeError. Bail whenever the room we
            # started with is no longer current.
            room = self.room
            if room is None or self._closed:
                return
            if text_turn is not None and (text_turn.granted or text_turn.consumed):
                pending = hearing.pending_turn
                if (pending is None or not pending.commits
                        or pending.granted or pending.consumed):
                    return
                # A turn end during the merged reply was withdrawn into
                # this waiting task. It must still serve that new turn.
                text_turn = pending
            if hearing is not None:
                hearing.active_turn = text_turn
            if not room.sessions:
                # Every member's session has been dropped. There is nobody to
                # give the floor to, and waiting anyway would spend 45 s per
                # turn discovering that. Say so instead — unless members are
                # being rebuilt (pipeline 2026-10-14a: a gateway restart drops
                # them all at once), in which case they are waited for, for
                # _REBUILD_WAIT_S at most.
                if await self._await_member_rebuilds(room) and (
                        self._closed or self.room is not room):
                    return
            if not room.sessions:
                self.session.store.event(
                    "group_turn_no_members", segment=self.segment,
                    interaction=self._interaction_id(),
                )
                return
            order = self.agent_order()

            # The transcript arrives while the participant is still speaking,
            # so by turn end their words are usually known. Give the floor to
            # whoever they addressed by name; otherwise let the director pick
            # from what was actually said, falling back to the interaction's
            # lead. This is what makes the room feel responsive rather than the
            # same character answering everything.
            # Route on THIS turn's words, not the previous turn's.
            # _last_user_text is almost never empty mid-conversation, so
            # waiting for it to be non-empty returned immediately with stale
            # text: the participant said "Priya" and the director routed on
            # whatever they had said the turn before. Wait for it to CHANGE.
            #
            # QUEUED TURNS (issue #24). That wait used to begin only once this
            # task held the floor, and it snapshotted the text THEN. A turn
            # spoken while another was being served got its transcript long
            # before the floor came free, so the snapshot was already its own
            # words, the wait ran its full ROUTE_TRANSCRIPT_WAIT for a change
            # that never came, and the room routed on nothing (answered up to
            # 14 s late, measured in S4A). It now waits for what has arrived
            # since the turn ENDED (`arrived_at`) and routes on every recorded
            # utterance no turn has routed on yet, merged in order
            # (_take_unrouted). Each one is still its own user_turn; only the
            # director's input is merged. And it holds on while the scribe
            # still owes a transcript for a commit it has already made, so an
            # utterance spoken just before the floor came free is routed with
            # the others rather than left behind.
            #
            # An utterance already waiting unrouted is evidence enough where
            # the scribe can say what it still owes, i.e. where it commits its
            # own buffer (the gpt route). On the Gemini routes it commits
            # nothing and `owed` is always False, so a transcript that landed
            # after its OWN turn had stopped waiting made this turn route at
            # once on those old words; its own transcript then did the same to
            # the next turn, and the room stayed one utterance behind for good.
            # There, what is waiting counts only if the latest of it arrived
            # after this turn's speech began (a transcript that lands while
            # the participant is still talking is this turn's); otherwise the
            # turn waits for a transcript since it ended, and the old words
            # are routed with it.
            counts_owed = bool(getattr(room.scribe, "owns_input_buffer", False))
            spec: Optional[dict] = None
            began = speech_began or 0.0
            deadline = time.time() + float(os.getenv("ROUTE_TRANSCRIPT_WAIT", "6"))
            wait_s = max(0.0, deadline - time.time())
            # A line still being heard again at the deadline is waited for,
            # within the check's own bound: routing then would route on
            # nothing, which is what the check exists to stop.
            late = deadline + _speech_check.timeout_s() + 1.0
            wake = self._route_wake = asyncio.Event()
            while time.time() < deadline or (
                    getattr(self, "_speech_checks_pending", 0) and time.time() < late):
                if wake is not None:
                    wake.clear()
                if text_turn is not None:
                    if all(hearing.commits[s].outcome != "pending"
                           for s in text_turn.commits):
                        break
                    try:
                        await asyncio.wait_for(wake.wait(), min(0.15, max(0.0, deadline - time.time())))
                    except asyncio.TimeoutError:
                        pass
                    continue
                waiting = bool(self._unrouted_user_texts) and (
                    counts_owed
                    or getattr(self, "_last_unrouted_at", 0.0) >= began)
                heard = waiting or self._transcripts_arrived != arrived_at
                owed = getattr(room.scribe, "awaiting_transcript", None)
                # A transcript that has arrived and is still being heard again
                # (_speech_check) is owed too: routing now would route without
                # it, or on nothing (pipeline 2026-09-30a).
                checking = getattr(self, "_speech_checks_pending", 0)
                owing = owed is not None and owed(wait_s)
                if heard and not owing and not checking:
                    break
                if heard and not owing and checking and spec is None:
                    # Meanwhile, ask the director on the line's live text
                    # (_speculative_route; pipeline 2026-09-30a).
                    spec = RealtimeVoiceSessionRunner._speculative_route(self, room)
                pause = 0.05 if checking else 0.15
                if wake is None:
                    await asyncio.sleep(pause)
                else:
                    try:
                        await asyncio.wait_for(wake.wait(), pause)
                    except asyncio.TimeoutError:
                        pass
            if self._closed or self.room is not room:
                if spec is not None:
                    spec["task"].cancel()
                return
            if text_turn is not None:
                # Reuse this deadline. Missing slots release later completions;
                # no grant starts a second STT wait.
                hearing.expire_pending(upto=max(text_turn.commits, default=0))
                await self._release_room_transcripts(room)
            got_transcript = (bool(self._unrouted_user_texts)
                              or self._transcripts_arrived != arrived_at)
            fresh = self._take_unrouted()
            if text_turn is not None:
                fresh = hearing.text(text_turn)
            elif hearing is not None and not fresh and not self._unreliable_arrivals:
                # A lost scribe may make no commit at all. It is still a
                # missing current turn, never a cue to answer the last one.
                text_turn = hearing.active_turn = HearingTurn()
            # The director's answer from while the check ran, if it was asked
            # exactly what it would be asked now: the same words after the
            # same history. Otherwise (the line was dropped, replaced, or the
            # room moved on meanwhile) it is thrown away.
            spec_routed = None
            if spec is not None:
                used = (fresh == spec["text"] and _history_key(
                    self.session.shared_history) == spec["history"])
                self.session.store.event(
                    "director_speculation", used=used, text=spec["text"],
                    started_s_before=round(time.time() - spec["started"], 3),
                    segment=self.segment, interaction=self._interaction_id())
                if used:
                    spec_routed = spec["task"]
                else:
                    spec["task"].cancel()
            # This turn has the transcript it will route on (or has given up
            # waiting): a later turn_ended is a new turn.
            self._group_turn_waiting = False

            # SCRIBE WATCHDOG (origin/main 169310c). The third way a scribe
            # dies, after the two GroupRoom already knows about: the socket is
            # fine, _went_deaf sees nothing, and it has simply stopped emitting
            # transcripts — seen after about six turns on native-audio. Two
            # consecutive participant turns with no transcript from anywhere is
            # the symptom, and reopen_scribe is the repair, the same repair
            # _went_deaf reaches for. Without a participant channel the
            # encounter records a perfect agent transcript and not one word the
            # participant said, which is the exact failure the scribe-commit
            # round existed to close.
            # Counted on ARRIVAL: a transcript the gate suppressed, or one
            # too short-voiced to route on, is still the scribe working.
            # (A probe pad's transcript is not counted as an arrival, but it
            # is the scribe answering too, so it resets the count as well.)
            unreliable, self._unreliable_arrivals = self._unreliable_arrivals, []
            if got_transcript or unreliable:
                self._turns_without_transcript = 0
            else:
                self._turns_without_transcript += 1
                if (self._turns_without_transcript >= 2
                        and self.room is not None
                        and self.room.scribe is not None):
                    self._turns_without_transcript = 0
                    try:
                        new_scribe = await self.room.reopen_scribe()
                        if self._scribe_pump is not None:
                            self._scribe_pump.cancel()
                        self._scribe_pump = asyncio.ensure_future(
                            self._pump_scribe(new_scribe))
                        self._pumps.append(self._scribe_pump)
                        self.session.store.event("scribe_reconnected")
                    except Exception as exc:  # noqa: BLE001
                        self.session.store.event(
                            "scribe_reconnect_failed",
                            message=redact_key(str(exc)))

            # NO ROOM REPLY FOR AN UNRELIABLE LINE (issues #21, #24; pipeline
            # 2026-09-24a). Something arrived for this turn, and all of it
            # was withheld from the director: a transcript a gate suppressed
            # (implausible_rate, no_speech, probe_pad, and since 10-12a
            # low_transcriber_confidence, not_english); not a low_confidence
            # one, which routes as before (24b). Routing on nothing here is
            # what answered the tester's phantom "I'm not a cat. I'm a
            # cat..." with Jordan and Alex: the director is handed an empty line and the
            # conversation so far, and picks somebody. So the director is not
            # called and nobody is granted the floor; the turn is written as
            # group_turn_skipped with what arrived, and released (the floor
            # lock is this block's; _group_turn_waiting is already down). A
            # turn for which NOTHING arrived still routes as before: that is
            # the scribe-failure case the director is prompted to handle.
            # Only what arrived since this turn's speech began: an older
            # stray (a transcript with no turn of its own) was recorded when
            # it came and says nothing about this turn.
            unreliable = [a for a in unreliable if a.get("at", 0.0) >= began]
            if not fresh and unreliable and not (text_turn is not None
                                                 and hearing.missing(text_turn)):
                self.session.store.event(
                    "group_turn_skipped", reason=unreliable[-1]["reason"],
                    text=" ".join(a["text"] for a in unreliable if a["text"]),
                    arrivals=unreliable, segment=self.segment,
                    interaction=self._interaction_id(),
                )
                await self._rerequest_unheard_cut(room, unreliable, began)
                return
            if not fresh and self._awaiting_participant and not (
                    text_turn is not None and hearing.accepted(text_turn)):
                # The scribe-failure routing above is on the conversation so
                # far; before the participant's first accepted line there is
                # none, and routing would have a character speak first
                # (pipeline 2026-09-28b).
                self.session.store.event(
                    "group_turn_skipped", reason="awaiting_participant",
                    text="", arrivals=[], segment=self.segment,
                    interaction=self._interaction_id(),
                )
                return
            if text_turn is not None and hearing.pending_turn is text_turn:
                hearing.pending_turn = None
            named_early = self._named_in(fresh)
            # A member the gateway closed is about to be back (pipeline
            # 2026-10-14a): routing waits for it rather than routing past it,
            # since every choice below reads who is in room.sessions; not when
            # the participant has named somebody who is here.
            if not (named_early and named_early in room.sessions) and (
                    await self._await_member_rebuilds(room)) and (
                    self._closed or self.room is not room):
                return
            if self._kept_owed is not None:
                # The last kept turn's line was never said: it does not count.
                self._kept_streak = max(0, self._kept_streak - 1)
                self._kept_owed = None
            first = named_early
            # What used to be the lead's unprompted opener is its answer to
            # the participant now (_first_room_reply_note): an unnamed turn
            # goes to the lead until it has spoken under that framing.
            lead = self._opening_agent
            lead_first = first is None and self.is_group() and lead in room.sessions
            if lead_first:
                first = lead
            # How `first` was chosen when nobody decided it (director_route,
            # #297): "opening_lead", "kept_last_speaker" or "rotation"; None
            # for a name or a director decision. Prod runs no director, so
            # without this a rotation reads as routing judgement.
            first_by: Optional[str] = "opening_lead" if lead_first else None
            keep_reason: Optional[str] = None
            skipped_last: Optional[str] = None
            rotated_from: Optional[str] = None
            # The no-signal route's last speaker and keep, which the late keep
            # re-check below re-decides against (not whoever has spoken since),
            # and whether `first` was reassigned off an absent member.
            route_last: Optional[str] = None
            route_kept = False
            reassigned = False
            # The director may return an ORDERED multi-speaker sequence (e.g.
            # [A, B, A]); capture it so the follow-up beats play it in order
            # instead of being re-decided by a second route() call. None when the
            # participant addressed someone directly (no director call was made).
            routed_seq = None
            # The per-speaker direction that came back with each of those ids,
            # positionally aligned with routed_seq. Held rather than dropped:
            # delivering it is the whole of _direct_member below.
            routed_intents: List[Optional[str]] = []
            # Set when the director produced no decision for this turn — the
            # gateway 401'd, timed out, or answered without a tool block — and
            # Director._fallback handed back cast[0] instead. That is not a
            # routing decision and must not be written as one: cast[0] is the
            # dominant character in every group spec, so a flaky gateway
            # recorded as judgement shows up in the analysis as inflated
            # dominance rather than as an outage, and group scenarios are half
            # the study. The entry carries its own reason and detail; keep them.
            route_fallback: Optional[dict] = None
            if first is not None and spec_routed is not None:
                # Addressed by name, or the lead's first reply: no director.
                spec_routed.cancel()
                spec_routed = None
            if first is None:
                try:
                    if spec_routed is not None:
                        routed = await spec_routed
                    else:
                        routed = await self.director.route(
                            self.session.shared_history, fresh
                        )
                    # turn_timing's director stage: the decision, not the
                    # director_route line, which is written only after the
                    # first speaker has finished.
                    _timer(self).director_decided()
                    route_fallback = next(
                        (r for r in routed if r.get("fallback")), None
                    )
                    # The direction travels WITH the speaker from here on, as a
                    # pair. It used to be dropped on this very line — `routed`
                    # entries are {agent_id, intent?} and this read agent_id and
                    # nothing else, which is why server/director.py's own
                    # docstring says the intent "existed in exactly one place, a
                    # local variable, for the length of one turn". A dict keyed
                    # by agent id would not do: the director returns ORDERED
                    # sequences, and [A, B, A] is two different directions for A.
                    candidates = [
                        (r.get("agent_id"), r.get("intent"))
                        for r in routed if r.get("agent_id") in room.sessions
                    ]
                    # The director only dedupes CONSECUTIVE speakers against its
                    # static cast, but room.sessions can shrink mid-encounter (a
                    # member's gateway session dropped), so filtering to live
                    # members can make previously non-adjacent duplicates adjacent
                    # (e.g. [A, dead, A] -> [A, A]). Collapse consecutive repeats
                    # so one agent is never handed the floor twice in a row, while
                    # a genuine [A, B, A] rebuttal (separated by B) is preserved.
                    collapsed = []
                    collapsed_intents = []
                    for c, c_intent in candidates:
                        if not collapsed or collapsed[-1] != c:
                            collapsed.append(c)
                            collapsed_intents.append(c_intent)
                    candidates = collapsed
                    routed_seq = candidates
                    routed_intents = collapsed_intents
                    # Anti-dominance: absent a direct address, prefer a
                    # candidate who did not just speak. If the director's only
                    # candidate is the character who just spoke, do not let
                    # them answer again: rotate to the next member instead
                    # (in production the director handed Dan four of five
                    # unnamed turns this way).
                    #
                    # Except (#297) when the turn answers or follows up on
                    # what that character just said (_keeps_last_speaker):
                    # then the director's pick stands.
                    keep = (self._keeps_last_speaker(fresh)
                            if candidates and candidates[0] == self._last_group_speaker
                            else None)
                    if keep:
                        first = candidates[0]
                        first_by, keep_reason = "kept_last_speaker", keep
                        self._kept_streak += 1
                        self._kept_owed = first
                    else:
                        first = next(
                            (c for c in candidates if c != self._last_group_speaker), None,
                        )
                    if (first is not None and candidates and first != candidates[0]
                            and candidates[0] == self._last_group_speaker):
                        skipped_last = candidates[0]
                    if first is None and candidates:
                        if self._last_group_speaker in order and len(order) > 1:
                            nxt = (order.index(self._last_group_speaker) + 1) % len(order)
                            first = order[nxt]
                            first_by, rotated_from = "rotation", self._last_group_speaker
                            self.session.store.event(
                                "dominance_rotated", from_agent=candidates[0], to_agent=first,
                            )
                        else:
                            first = candidates[0]
                except Exception as exc:  # noqa: BLE001
                    # route() contains its own gateway failures and degrades to
                    # _fallback, so reaching here means the call itself broke.
                    # Either way no decision was made, which is what the
                    # director_route line below has to say.
                    self.session.store.event(
                        "director_error", message=redact_key(str(exc))
                    )
                    route_fallback = {
                        "reason": "director_route_raised",
                        # Scrubbed where the gateway's words are captured, not
                        # only where they are written. This dict outlives the
                        # handler and is read again 200 lines below, so holding
                        # a raw 401 body in it leaves the record one new sink
                        # away from carrying a live credential.
                        "detail": redact_key(str(exc)),
                    }
            if self._closed or self.room is not room:
                return
            if first is None:
                # No signal at all: rotate the floor instead of always
                # falling back to the cast's first-listed character. This is
                # the path prod runs (DIRECTOR_ROUTE=0). An answer or a
                # follow-up to whoever just spoke stays with them (#297).
                route_last = self._last_group_speaker
                keep = self._keeps_last_speaker(fresh, last=route_last)
                first_by = "rotation"
                if keep and route_last in room.sessions:
                    first = route_last
                    first_by, keep_reason = "kept_last_speaker", keep
                    route_kept = True
                    self._kept_streak += 1
                    self._kept_owed = first
                elif self._last_group_speaker in order and len(order) > 1:
                    nxt = (order.index(self._last_group_speaker) + 1) % len(order)
                    first = order[nxt]
                    rotated_from = self._last_group_speaker
                else:
                    first = order[0]
            if first not in room.sessions:
                # Direct address and the rotation both pick from the scenario's
                # cast, not from who is still on the wire, so a name spoken to a
                # character whose session has dropped used to reselect that
                # character every single turn — each one a briefed beat handed to
                # nobody and 45 s of dead air. Rotate to someone who can actually
                # answer, the way _probe_room already does.
                live = [a for a in order if a in room.sessions]
                if not live:
                    self.session.store.event(
                        "group_turn_no_members", segment=self.segment,
                        interaction=self._interaction_id(),
                    )
                    return
                wanted_speaker = first
                reassigned = True
                first = next(
                    (a for a in live if a != self._last_group_speaker), live[0]
                )
                self.session.store.event(
                    "speaker_unavailable", wanted=wanted_speaker,
                    reassigned_to=first, segment=self.segment,
                )

            # The direction the director wrote for whoever is actually about to
            # speak, and only theirs. Looked up by identity rather than by
            # position, because `first` is not always routed_seq[0]: the
            # anti-dominance filter above skips a candidate who just spoke, and
            # the availability check can hand the turn to someone else again. A
            # reassigned speaker who was ALSO routed keeps their own direction
            # and never inherits the missing character's — the same rule the
            # planted beats have had since _trigger_agent, for the same reason:
            # a note written for Dan, performed by Priya, is a direction the
            # instrument never actually staged, recorded as though it had been.
            first_intent = None
            if routed_seq and first in routed_seq:
                first_intent = routed_intents[routed_seq.index(first)]

            # Group mode has no per-turn re-brief otherwise, so its planted
            # (scored) triggers would never fire. Fold the next beat into the
            # chosen speaker's brief now, while they are between responses.
            #
            # But only if the beat is theirs. A planted beat is written for a
            # named character — S4A i1 t2 is Dan restating Chris's idea as his
            # own — and the router picks the speaker from what the participant
            # just said, which has nothing to do with whose beat is next. Hand
            # Dan's beat to Priya and she is told to perform a line her own
            # brief and identity block forbid ("Dan and Chris are other people
            # in this scene, not you"), and the trigger is logged as fired with
            # its ESCI items either way: a beat the instrument never actually
            # staged, recorded as though it had been. _probe_room already binds
            # by name through _trigger_agent; do the same here, and when the
            # routed speaker is not the beat's character leave the beat unspent
            # rather than spending it on someone who cannot perform it. It
            # keeps for the turn its own character takes the floor, or for the
            # silence probe, which routes to that character deliberately. A
            # beat that names nobody is unowned and belongs to whoever speaks.
            pending = self._next_trigger()
            owner = self._trigger_agent(pending) if pending else None
            # Bound on both branches. The retraction below reads these, and it
            # runs whenever the floor grant fails — including on the deferral
            # branch, where no beat was spent. Binding them only inside the
            # else raised UnboundLocalError there, which killed the group turn
            # task and left the room's floor held, so nobody could answer the
            # participant for the rest of the interaction.
            spent_idx, spent_fired = self._trigger_idx, len(self._fired)
            # #297: nor on a turn that holds no answer yet. Ben (S3A, cascade)
            # spent 6 of 15 beats on "Um", "I think", "Uh, what", "So": the
            # character performed its next scripted move over a participant
            # still finding their words. A filler-only turn is answered as
            # usual and the beat waits for the next turn with words in it, up
            # to ROOM_BEAT_FILLER_DEFER such turns in a row. Cascade rooms
            # only (text_turn is the cascade text relay): the evidence is
            # cascade, and gpt/native keep their briefs; widening this is its
            # own version bump. Any other turn the fold sees resets the count,
            # an ownership deferral included, so the cap counts consecutive
            # fillers and not a per-beat total.
            filler_turn = (pending is not None and text_turn is not None
                           and _realtime.room_beat_filler_defers() > 0
                           and _realtime.is_beat_filler(fresh))
            filler_held = False
            # A filler turn that then goes unanswered (suppressed, grant
            # failed) gives its count back, so the cap counts fillers that
            # were heard. An at-cap filler too: its brief reset the count,
            # and a beat given back must not let the next filler be held.
            filler_n_before = self._filler_defer_n
            if pending is not None and not filler_turn:
                self._filler_defer_n = 0
            # The ownership deferral is written once per turn: a late re-route
            # to another non-owner does not write a second row for the beat.
            owner_deferred = False
            if pending is not None and owner is not None and owner != first:
                owner_deferred = True
                self.session.store.event(
                    "trigger_deferred",
                    trigger_id=pending["id"],
                    interaction=self._interaction_id(),
                    segment=self.segment,
                    index=self._trigger_idx,
                    agent_id=owner,
                    routed_to=first,
                    reason="beat_belongs_to_another_character",
                )
                # Deferring is correct, but a beat that keeps deferring because
                # its character never gets the floor is an interaction quietly
                # running out of scored moments, and only the console can catch
                # that while there is still time to advance the encounter.
                await self._encounter_event(
                    "trigger_deferred", agent_id=owner,
                    detail=f"beat {pending['id']} belongs to {owner}; "
                           f"this turn routed to {first}",
                )
            elif (filler_turn and self._filler_defer_n
                  < _realtime.room_beat_filler_defers()):
                # Not briefed, so not spent: _trigger_idx stays at spent_idx
                # and the director's own intent (below) is delivered instead.
                # No console notice: fillers are ordinary, the row is enough.
                self._filler_defer_n += 1
                filler_held = True
                self.session.store.event(
                    "trigger_deferred",
                    trigger_id=pending["id"],
                    interaction=self._interaction_id(),
                    segment=self.segment,
                    index=self._trigger_idx,
                    agent_id=owner,
                    routed_to=first,
                    reason="filler_turn",
                    text=fresh[:80],
                    defers=self._filler_defer_n,
                    cap=_realtime.room_beat_filler_defers(),
                )
            else:
                # _brief_member SPENDS the beat: it writes trigger_fired,
                # appends to _fired and advances _trigger_idx. The grant below
                # can still fail on a member whose session has died, and a beat
                # nobody spoke must not be counted as one the participant
                # faced, so the snapshot above is what puts it back.
                await self._brief_member(first)
            if self._closed or self.room is not room:
                return

            # The director's own direction for this turn, delivered to the one
            # character it was written for. Nothing carried it before: this
            # method read agent_id out of each routed entry and dropped the
            # rest, and _speak_as — the only function that ever delivered an
            # intent — has no callers, so in a room the direction was composed,
            # validated, recorded and never spoken to anybody.
            #
            # Second to the planted beat, never alongside it. A beat is the
            # scored independent variable and it arrives by this same route, so
            # a turn that has just briefed one is a turn whose actor has already
            # been told what to do; appending a second DIRECTOR NOTE would put
            # two directions in one brief and leave a rater unable to say which
            # one the reply answered, and the second session.update would also
            # replace the first (a brief is whole-session, not a patch), so the
            # beat would be the one lost. `_trigger_idx` moving is _brief_member
            # spending a beat, and it is the only reliable sign of it — the
            # deferral branch above leaves it where it was.
            if first_intent and self._trigger_idx == spent_idx:
                await self._direct_member(first, first_intent)
            elif first_intent:
                self.session.store.event(
                    "director_intent_yielded", agent_id=first,
                    segment=self.segment, interaction=self._interaction_id(),
                    intent=first_intent, reason="planted_beat_briefed",
                )

            # #299: the participant may only have paused. Hold the grant while
            # they go on, so their next line joins this turn below
            # (merge_accepted) instead of drawing a second reply.
            if text_turn is not None:
                await self._await_participant_resume(room, text_turn)
                if self._closed or self.room is not room:
                    return
            self._response_done.clear()
            # _grant (origin/main) first: it plays a reply this member has
            # ALREADY made rather than asking for a second one, and falls
            # through to room.give_floor when there is nothing to adopt.
            # Every failure path below is ours and is unchanged: _grant
            # returns give_floor's own None when the grant fails.
            while text_turn is not None:
                # Last routing checkpoint: a named late line during briefing
                # can replace the first speaker. After the first grant, every
                # late line is context only, including for follow-ups.
                selected = room.session_for(first)
                if selected is not None:
                    await room.deliver_participant(first, selected)
                hearing.merge_accepted(text_turn)
                late_fresh = hearing.text(text_turn)
                if not hearing.accepted(text_turn) and not hearing.missing(text_turn):
                    # Suppression learned during the brief still precedes the
                    # grant. Nothing was said, so give its beat back.
                    if self._trigger_idx != spent_idx:
                        await self._give_beat_back(first, spent_idx, spent_fired,
                                                  probing=False, reason="transcript_suppressed")
                    self._drop_undelivered_intent(first, "transcript_suppressed")
                    self._take_unrouted()
                    if filler_turn:
                        self._filler_defer_n = filler_n_before
                    self.session.store.event("group_turn_skipped", reason="transcript_suppressed",
                                             text="", segment=self.segment,
                                             interaction=self._interaction_id())
                    return
                late_named = self._named_in(late_fresh)
                if late_fresh != fresh and late_named in room.sessions and late_named != first:
                    if self._trigger_idx != spent_idx:
                        await self._give_beat_back(first, spent_idx, spent_fired,
                                                  probing=False, reason="late_address")
                    self._drop_undelivered_intent(first, "late_address")
                    old = room.session_for(first)
                    if old is not None:
                        agent = next(a for a in room.agents if a.id == first)
                        await old.update_instructions(self._instructions_for(agent))
                    first, first_intent = late_named, None
                    routed_seq, routed_intents = None, []
                    lead_first = False
                    first_by = keep_reason = rotated_from = skipped_last = None
                    # A line with a name in it is never a filler (#297).
                    filler_held = filler_turn = False
                    self._filler_defer_n = 0
                    pending = self._next_trigger()
                    owner = self._trigger_agent(pending) if pending else None
                    if owner is None or owner == first:
                        await self._brief_member(first)
                    continue
                # #297: the keep is decided again on the merged line, as the
                # name is above. Since #299 Ben's split turns ("Um" [pause]
                # "what's in your queue?") are joined here, after the speaker
                # was chosen on the first half; only for a route nobody
                # decided (no name, no director, not the lead, not reassigned
                # off an absent member), against the route's own last
                # speaker, and only when the keep itself changes.
                if (late_fresh != fresh and late_named is None and not routed_seq
                        and not reassigned and route_last is not None
                        and _realtime.room_keep_addressee() > 0
                        and first_by in ("kept_last_speaker", "rotation")):
                    was_kept = route_kept
                    last = route_last
                    keep = self._keeps_last_speaker(
                        late_fresh, streak=self._kept_streak - int(was_kept),
                        last=last)
                    if bool(keep) == was_kept:
                        target = first
                    elif keep and last in room.sessions:
                        target = last
                    elif not keep and last in order and len(order) > 1:
                        target = order[(order.index(last) + 1) % len(order)]
                    else:
                        target = first
                    if target != first and target in room.sessions:
                        if self._trigger_idx != spent_idx:
                            await self._give_beat_back(first, spent_idx, spent_fired,
                                                      probing=False, reason="late_keep")
                        self._drop_undelivered_intent(first, "late_keep")
                        old = room.session_for(first)
                        if old is not None:
                            agent = next(a for a in room.agents if a.id == first)
                            await old.update_instructions(self._instructions_for(agent))
                        self._kept_streak += int(bool(keep)) - int(was_kept)
                        self._kept_owed = target if keep else None
                        route_kept = bool(keep)
                        first, first_intent = target, None
                        first_by = "kept_last_speaker" if keep else "rotation"
                        keep_reason = keep
                        rotated_from = None if keep else last
                        # The merged line has words in it (a keep is never a
                        # filler), so the filler hold is over (#297).
                        filler_held = filler_turn = False
                        self._filler_defer_n = 0
                        pending = self._next_trigger()
                        owner = self._trigger_agent(pending) if pending else None
                        if owner is None or owner == first:
                            await self._brief_member(first)
                        elif not owner_deferred:
                            # A kept route may land on a non-owner: the beat
                            # waits for its own character, as at the fold.
                            owner_deferred = True
                            self.session.store.event(
                                "trigger_deferred",
                                trigger_id=pending["id"],
                                interaction=self._interaction_id(),
                                segment=self.segment,
                                index=self._trigger_idx,
                                agent_id=owner,
                                routed_to=first,
                                reason="beat_belongs_to_another_character",
                            )
                        continue
                    keep_reason = keep if first_by == "kept_last_speaker" else None
                fresh = hearing.text(text_turn)
                if (filler_held and not hearing.missing(text_turn)
                        and not _realtime.is_beat_filler(fresh)):
                    # #297: the resume hold merged words into the filler the
                    # beat was held over ("Um" + the rest of the sentence), so
                    # the turn has its answer after all and the beat is spent
                    # here. Its brief replaces the director intent delivered
                    # at the fold, so that intent is retracted first; the
                    # firing is stored on the ungranted turn and written by
                    # the branch below, or given back if it clarifies. A brief
                    # that did not land (trigger_brief_failed, no session)
                    # leaves _trigger_idx where it was: the delivered intent
                    # then stays, and so does the hold. A brief that did land
                    # has replaced _pending_direction with the beat's, so the
                    # intent is retracted from the snapshot.
                    before_brief, held = self._trigger_idx, self._pending_direction
                    await self._brief_member(first)
                    if self._trigger_idx != before_brief:
                        beat, self._pending_direction = self._pending_direction, held
                        self._drop_undelivered_intent(first, "planted_beat_briefed")
                        self._pending_direction = beat
                        filler_held = filler_turn = False
                        self._filler_defer_n = 0
                        self.session.store.event(
                            "trigger_filler_rearmed",
                            trigger_id=pending["id"] if pending else None,
                            interaction=self._interaction_id(),
                            segment=self.segment,
                            index=spent_idx,
                            agent_id=first,
                            text=fresh[:80],
                        )
                text_turn.route_text = fresh
                text_turn.clarification = hearing.missing(text_turn)
                if text_turn.clarification:
                    await self._give_beat_back(first, spent_idx, spent_fired,
                                              probing=False, reason="transcript_missing")
                    self._drop_undelivered_intent(first, "transcript_missing")
                    if selected is not None:
                        agent = next(a for a in room.agents if a.id == first)
                        await self._deliver_brief(selected, self._instructions_for(agent))
                elif text_turn.trigger_fired is not None:
                    self.session.store.event("trigger_fired", **text_turn.trigger_fired)
                    text_turn.trigger_fired = None
                self._take_unrouted()
                break
            self._kept_said = None
            granted = await self._grant(first)
            if granted is None:
                # Its session went while it was being granted the floor: once
                # it is back, the turn is its again (pipeline 2026-10-14a).
                granted = await self._regrant_after_drop(
                    room, first, why="grant_failed")
                if self._closed or self.room is not room:
                    return
            if granted is None:
                # A failed grant means nobody was asked to speak, so there is
                # nothing to wait for. Falling through to the wait below spent
                # the full 45 s on every such turn — and give_floor sets
                # `speaking` before it fails and pops the member, so throughout
                # that wait `speaking` named someone no longer in the room, which
                # makes every other member's has_floor test False and their
                # replies get cancelled as unsolicited. The room was provably
                # mute for the whole timeout, once per turn, for as long as the
                # participant kept addressing the character that dropped.
                room.speaking = None
                self.session.store.event(
                    "floor_grant_failed", agent_id=first, segment=self.segment,
                    interaction=self._interaction_id(),
                )
                if pending is not None and self._trigger_idx != spent_idx:
                    # Put the beat back and retract the claim that it landed.
                    # The trigger_fired line already written stays in the
                    # append-only log, so this event carries the same `index` to
                    # cancel it out; everything that counts coverage nets the
                    # two.
                    self.session.store.event(
                        "trigger_undelivered",
                        trigger_id=self._fired[-1] if self._fired else None,
                        interaction=self._interaction_id(),
                        segment=self.segment,
                        index=spent_idx,
                        agent_id=first,
                        probing=False,
                        reason="floor_grant_failed",
                    )
                    await self._encounter_event(
                        "trigger_undelivered", agent_id=first,
                        detail=f"beat {self._fired[-1] if self._fired else '?'} "
                               "was briefed and never spoken (floor_grant_failed)",
                        severity="error",
                    )
                    self._trigger_idx = spent_idx
                    del self._fired[spent_fired:]
                    # The direction was never spoken, so it must not be left
                    # pending and paired with whichever turn finalises next.
                    self._pending_direction = None
                self._drop_undelivered_intent(first, "floor_grant_failed")
                if filler_turn:
                    self._filler_defer_n = filler_n_before
                return
            regranted = False
            asked_after_held_end = False
            while True:
                try:
                    await asyncio.wait_for(self._response_done.wait(), timeout=45)
                    if self.room is not None and self.room.speaking == first:
                        self.room.speaking = None
                except asyncio.TimeoutError:
                    if self._closed or self.room is not room:
                        return
                    rt_dbg = room.session_for(first)
                    log = (rt_dbg.debug_log if rt_dbg else None) or []
                    self.session.store.event(
                        "group_turn_timeout", agent_id=first,
                        granted=granted is not None,
                        still_in_room=rt_dbg is not None,
                        ws_open=bool(rt_dbg and rt_dbg.ws is not None),
                        events_seen=len(log),
                        tail=[et for _, et, _ in log[-8:]],
                    )
                    if rt_dbg is not None:
                        rt_dbg.clear_response_state()
                if self._closed or self.room is not room:
                    return
                if (not asked_after_held_end
                        and await self._held_end_left_floor_silent(first)):
                    # Its whole reply was a held end_conversation call, so the
                    # participant's line drew no speech (issue #181). The
                    # floor is its again, once; a second call in that reply
                    # is answered and not asked after, so the two cannot loop.
                    asked_after_held_end = True
                    if self._closed or self.room is not room:
                        return
                    self._response_done.clear()
                    again = await self._grant(first)
                    self.session.store.event(
                        "held_call_reply", requested=again is not None,
                        agent_id=first, segment=self.segment,
                        interaction=self._interaction_id(), room=True)
                    if again is not None:
                        granted = again
                        continue
                    if room.speaking == first:
                        room.speaking = None
                if (self._resume_dropped.pop(first, None) is granted
                        and granted is not None):
                    # The participant resumed before any of this reply played
                    # and it was cut unheard (#322): the turn is answered once,
                    # as the participant's next commit, and the beat briefed
                    # for this reply goes back, as for a member lost before
                    # its reply reached the page.
                    if room.speaking == first:
                        room.speaking = None
                    if pending is not None:
                        await self._give_beat_back(
                            first, spent_idx, spent_fired, probing=False,
                            reason="reply_unheard_on_resume")
                    self._drop_undelivered_intent(
                        first, "reply_unheard_on_resume")
                    if filler_turn:
                        self._filler_defer_n = filler_n_before
                    return
                if self._dropped_unanswered.get(first) is not granted:
                    # Nothing dropped, or a session this grant never went to.
                    self._dropped_unanswered.pop(first, None)
                    if self._kept_owed == first and self._kept_said == first:
                        # The kept turn's own reply was said: it counts. An
                        # empty reply, a timeout or a reply never retried
                        # leaves it owed, for the next route to take back.
                        self._kept_owed = None
                    break
                # Its session went before any of its reply reached the page
                # (pipeline 2026-10-14a). Given the floor again once it is
                # back, once; otherwise the turn ends as one whose grant
                # failed does: its beat goes back, no follow-up talks past a
                # line nobody heard, and the participant's next line is routed.
                again = None if regranted else await self._regrant_after_drop(
                    room, first, why="dropped_unanswered")
                if again is None:
                    self._dropped_unanswered.pop(first, None)
                    if self._closed or self.room is not room:
                        return
                    if room.speaking == first:
                        room.speaking = None
                    if pending is not None:
                        await self._give_beat_back(
                            first, spent_idx, spent_fired, probing=False,
                            reason="member_lost")
                    self._drop_undelivered_intent(first, "member_lost")
                    if filler_turn:
                        self._filler_defer_n = filler_n_before
                    return
                granted, regranted = again, True

            # The transcript arrived with that first commit; a direct address
            # we could not honour up front gets the next turn instead. Only a
            # name from THIS turn counts, a name said last turn is history.
            if text_turn is None and not fresh and self._unrouted_user_texts:
                fresh = self._take_unrouted()
            named = self._named_in(fresh)
            followups = []
            # One direction per follow-up, positionally aligned with it, so a
            # speaker taken out of the sequence takes their own note with them
            # and never somebody else's. Every branch below fills both lists or
            # neither.
            followup_intents: List[Optional[str]] = []
            # On the gpt route, a second voice granted the floor after the
            # addressed character has answered does not chime in the way the
            # Gemini characters do; it narrates that it is waiting ("I'm
            # holding for Chris.", "I'll stay quiet and let Jordan answer
            # that."), which reads as filler. There, a direct address is
            # answered by the addressee alone.
            addressee_answered = bool(named) and named == first and any(
                is_openai_realtime(getattr(m, "model", "") or "")
                for m in room.sessions.values()
            )
            if text_turn is not None and text_turn.clarification:
                # A clarification is the only response to a missing turn.
                pass
            elif named and named != first:
                # A name spoken THIS turn is a direct address and overrides the
                # director's planned sequence — and with it the direction the
                # director wrote for the speaker it displaced. Nothing was ever
                # written for this one, so they take the floor undirected rather
                # than inheriting a note meant for another character.
                followups.append(named)
                followup_intents.append(None)
            elif addressee_answered:
                self.session.store.event("followups_skipped_after_address", agent_id=first)
            elif routed_seq is not None:
                # Honour the director's ORDERED sequence from the first route()
                # call (e.g. [A, B, A]) instead of discarding it and re-deciding
                # with a second LLM call: play the speakers that followed `first`
                # in the returned order, so an authored back-and-forth (g5's
                # [claire, arjun, claire]) actually plays. Bounded by the
                # director's own max sequence length.
                idx = routed_seq.index(first) if first in routed_seq else -1
                followups = routed_seq[idx + 1:][: DIRECTOR_MAX_SPEAKERS - 1]
                # Sliced identically, off the list built beside routed_seq, so
                # the pairing survives an [A, B, A] sequence where the same
                # character is routed twice with two different directions.
                followup_intents = routed_intents[idx + 1:][
                    : DIRECTOR_MAX_SPEAKERS - 1]
            else:
                # Direct-address opener: no director sequence was produced, so ask
                # for a single follow-up to keep the room responsive.
                try:
                    routed = await self.director.route(
                        self.session.shared_history, fresh
                    )
                    # A named first speaker skipped the director; this is
                    # then its first decision this turn (turn_timing).
                    _timer(self).director_decided()
                except Exception as exc:  # noqa: BLE001, never break the room
                    self.session.store.event(
                        "director_error", message=redact_key(str(exc))
                    )
                    routed = []
                    route_fallback = route_fallback or {
                        "reason": "director_route_raised",
                        "detail": redact_key(str(exc)),
                    }
                else:
                    # `or`, not a plain assignment. This branch is also reached
                    # after the FIRST route() call raised and left `first` to
                    # the rotation above, and a second call that happens to
                    # succeed does not retroactively make that rotated speaker
                    # a director decision. Overwriting here would clear the
                    # flag and write exactly the false record this carries.
                    route_fallback = route_fallback or next(
                        (r for r in routed if r.get("fallback")), None
                    )
                served = [
                    (r.get("agent_id"), r.get("intent")) for r in routed
                    if r.get("agent_id") in room.sessions
                    and r.get("agent_id") != first
                ][:1]
                followups = [aid for aid, _ in served]
                followup_intents = [intent for _, intent in served]
            if self._closed or self.room is not room:
                return

            # `fallback` is the difference between "the director chose these
            # speakers" and "the director was unreachable and the room played
            # cast[0] anyway". Both used to be written as the former, so an
            # encounter whose director was dead throughout read in the record
            # exactly like a steered one, and the truth was only recoverable by
            # joining director_error on timestamp — a join nothing in this repo
            # performs. Director._fallback already tags its entry for exactly
            # this; carry the tag rather than dropping it.
            self.session.store.event(
                "director_route", speakers=[first] + followups, addressed=named,
                # The lead taking an unnamed first line under its FIRST REPLY
                # note: the director was not asked who speaks first, so this
                # is no more routing judgement than a fallback is.
                first_by=first_by,
                # #297, payload only (tools/load_analysis_db.py): the
                # director's ids, the last speaker it named but the room
                # skipped, who a rotation moved on from, and a keep's reason
                # and how many turns in a row it has now kept.
                candidates=list(routed_seq) if routed_seq else None,
                skipped_last=skipped_last,
                rotated_from=rotated_from,
                keep_reason=keep_reason,
                kept_streak=(self._kept_streak
                             if first_by == "kept_last_speaker" else None),
                fallback=route_fallback is not None,
                fallback_reason=(route_fallback or {}).get("reason"),
                fallback_detail=redact_key(
                    str((route_fallback or {}).get("detail") or "")
                ) or None,
            )
            if route_fallback is not None:
                await self._encounter_event(
                    "director_fallback", agent_id=first,
                    detail=f"{route_fallback.get('reason')}: "
                           f"{route_fallback.get('detail')}; "
                           f"the room played {first} without a routing decision",
                    severity="error",
                )
            for aid, intent in zip(followups, followup_intents):
                if self._closed or self.room is not room:
                    break
                # Not before the line before it has been heard out, plus the
                # gap (_await_followup_gap). Waited for ahead of the direction
                # below, so a follow-up that yields was never told anything.
                yielded = await self._await_followup_gap(room)
                if self._closed or self.room is not room:
                    break
                if yielded:
                    # Dropped, with every speaker after it, not kept for
                    # later. The sequence was the director's answer to the
                    # turn before the participant spoke again; played after
                    # their words it has the room carry on past them, which
                    # is what #24 is about. What they said is routed afresh as
                    # the next turn: only a line the director will route
                    # yields (29b). A barge-in that stopped the line before
                    # is this case too once their line lands, and that line's
                    # cut is the barge-in's to write.
                    self.session.store.event(
                        "followup_yielded", agent_id=aid, reason=yielded,
                    )
                    break
                # Directed immediately before the grant and never mid-reply:
                # the previous speaker's response_done is what this loop has
                # just waited for, and a follow-up on a family where the floor
                # is real has produced nothing of its own in the meantime. That
                # is the same ordering _brief_member and give_floor already
                # rely on, and the room refuses to carry a direction at all on
                # the family where a session.update can land mid-response and
                # mute a member (GroupRoom.steering_is_real).
                if intent:
                    await self._direct_member(aid, intent)
                    if self._closed or self.room is not room:
                        return
                self._response_done.clear()
                follow = await self._grant(aid)
                if follow is None:
                    # As for the first speaker (pipeline 2026-10-14a).
                    follow = await self._regrant_after_drop(
                        room, aid, why="grant_failed")
                    if self._closed or self.room is not room:
                        return
                if follow is None:
                    self._drop_undelivered_intent(aid, "floor_grant_failed")
                    # Nobody was asked to speak, so there is nothing to wait
                    # for: this waited the whole 45 s timeout, with the floor
                    # named for a member who was not there.
                    if room.speaking == aid:
                        room.speaking = None
                    continue
                regranted = False
                while True:
                    try:
                        await asyncio.wait_for(self._response_done.wait(), timeout=45)
                        if self.room is not None and self.room.speaking == aid:
                            self.room.speaking = None
                    except asyncio.TimeoutError:
                        self.session.store.event("group_turn_timeout", agent_id=aid)
                    if self._closed or self.room is not room:
                        return
                    if self._dropped_unanswered.get(aid) is not follow:
                        self._dropped_unanswered.pop(aid, None)
                        break
                    # Lost before its line reached the page, as the first
                    # speaker can be: once more once it is back, or not at all.
                    again = None if regranted else await self._regrant_after_drop(
                        room, aid, why="dropped_unanswered")
                    if again is None:
                        self._dropped_unanswered.pop(aid, None)
                        if self._closed or self.room is not room:
                            return
                        if room.speaking == aid:
                            room.speaking = None
                        self._drop_undelivered_intent(aid, "member_lost")
                        break
                    follow, regranted = again, True
            room.speaking = None
        # The steering review, off the floor (issue #25): the next routed turn
        # no longer waits for it. See _spawn_room_steer.
        self._spawn_room_steer()
        # A group interaction otherwise has no automatic exit: the 1:1 path
        # reaches _maybe_advance from _finalize_turn, but the group path never
        # did, so S3/S4 stalled in interaction 1 unless an actor happened to
        # call end_conversation or the participant clicked 'move on'. Same
        # turn-and-time gate as 1:1 — _maybe_advance decides.
        #
        # Spawned as a task that is deliberately NOT tracked as a group turn:
        # advancing runs _close_room, which cancels every tracked group turn,
        # and this method is running inside one of them. Advancing inline would
        # cancel the advance halfway through tearing the room down and leak the
        # member sockets.
        if not self._closed:
            asyncio.ensure_future(self._advance_when_spent())

    async def _advance_when_spent(self) -> None:
        """_maybe_advance off the group-turn task, with its errors logged.

        Untracked tasks lose their exceptions, and the chain below reaches
        _enter and the gateway, so a hiccup there must land in the session log
        rather than vanish."""
        try:
            await self._maybe_advance()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.session.store.event(
                "voice_error", where="group_maybe_advance",
                message=redact_key(str(exc)),
            )
            await self._encounter_event(
                "voice_error", detail=f"group_maybe_advance: {exc}",
                severity="error",
            )

    # Quiet this long before the resume hold lets go: the VAD's speech end and
    # the turn close that follows it are separate events, and the grant must
    # not slip through between them.
    RESUME_QUIET_S = 0.2

    def _resume_pending(self, room, text_turn, *, holding: bool = False) -> Optional[str]:
        """Why the participant may still be adding to `text_turn`, or None.

        Their voice alone STARTS a hold only at the barge-in bar (loud and
        sustained, vad.barge_in): a cough, a laugh, an "mm" or a click opened
        the plain VAD and held an ordinary reply about 2 s for nothing (review
        of #299, reproduced). Once holding, the plain VAD keeps it, so the dips
        between words do not let the grant slip through mid-sentence."""
        hearing = getattr(room, "hearing", None)
        last = max(text_turn.commits, default=0)
        if hearing is not None and any(
                seq > last and slot.outcome == "pending" and not slot.turn.granted
                and not slot.turn.consumed
                for seq, slot in list(hearing.commits.items())):
            return "transcript_owed"
        if getattr(self, "_participant_turn_closing", False):
            return "turn_closing"
        if getattr(self, "_speech_checks_pending", 0):
            return "speech_check"
        # Not the VAD alone while a line is still playing: the page's speakers
        # can open it on a character's voice (as in _await_followup_gap).
        vad = getattr(self, "vad", None)
        voiced = vad is not None and (vad.speaking if holding
                                      else (vad.speaking and vad.barge_in))
        if voiced and RealtimeVoiceSessionRunner._heard_to_end(self, time.time()):
            return "participant_speaking"
        return None

    async def _await_participant_resume(self, room, text_turn) -> None:
        """THE RESUME HOLD (#299). Ben, S3A 2026-11-15: in 14 of 59 lines a
        second character began 0.0-0.9 s after the first. Each time he had
        paused about 1 s mid-sentence, the 900 ms end of turn committed the
        first half, a character was granted it, and he went on speaking
        before that reply played; the second half was then routed as its own
        turn while the floor was still held, and its reply queued on the page
        right behind the first. In 12 of the 14 he was already speaking again
        when the first character was granted.

        So before the first grant of a turn, wait while he is still talking,
        his next turn is being closed, or its transcript is still owed (or
        being heard again). The grant site's merge_accepted then folds the
        second half into this turn, and one character answers all of it; the
        queued turn finds itself consumed and returns. When he has stopped,
        nothing is waited for. The event says how long, why, and whether the
        turn grew.

        Two bounds (#322). Snehasish, S3A 2026-11-24: the participant spoke in
        long turns (8 of 14 over 8 s, the longest 29 s), and both holds of that
        session ran out at 8 s while they were mid-sentence; the character was
        granted and spoke over them, and the rest of the sentence then drew a
        second reply. So ROOM_RESUME_HOLD_S no longer runs while their voice
        is heard: it bounds the wait for what is owed AFTER they were last
        heard speaking (a turn closing, a transcript, a speech check). Their
        voice itself is bounded only by ROOM_RESUME_SPEAKING_MAX_S from the
        start of the hold, which is there for a microphone that never goes
        quiet, not for a long speaker."""
        hold = _realtime.room_resume_hold_s()
        if hold <= 0:
            return
        ceiling = max(hold, _realtime.room_resume_speaking_max_s())
        start = time.time()
        bound_from = start
        quiet_since = None
        first_why = None
        capped = False
        capped_by = None
        while not self._closed and self.room is room:
            now = time.time()
            why = RealtimeVoiceSessionRunner._resume_pending(
                self, room, text_turn, holding=first_why is not None)
            if why is not None:
                first_why = first_why or why
                quiet_since = None
            elif first_why is None:
                return  # nothing pending at all: grant at once, as before
            elif quiet_since is None:
                quiet_since = now
            elif now - quiet_since >= RealtimeVoiceSessionRunner.RESUME_QUIET_S:
                break
            if why == "participant_speaking":
                bound_from = now
            if now - start >= ceiling:
                capped, capped_by = True, "speaking_max"
                break
            if now - bound_from >= hold:
                capped, capped_by = True, "hold"
                break
            await asyncio.sleep(0.05)
        commits_before = len(text_turn.commits)
        hearing = getattr(room, "hearing", None)
        grew = False
        if hearing is not None:
            grew = hearing.merge_accepted(text_turn)
        self.session.store.event(
            "participant_resume_held", reason=first_why,
            waited_s=round(time.time() - start, 3), capped=capped,
            capped_by=capped_by, merged=grew, commits=len(text_turn.commits),
            commits_before=commits_before, segment=self.segment,
            interaction=self._interaction_id())

    async def _await_followup_gap(self, room) -> Optional[str]:
        """THE FOLLOW-UP GAP (issues #24 and #48; the researchers' decision of
        2026-09-29, room pacing 2026-09-29a and b). The next character of a room
        turn waits until the line before it has finished playing on the page
        and FOLLOWUP_GAP_S (1.0 s) of silence has followed. None when it may
        take the floor; otherwise why the participant has it instead.

        It used to be granted at the previous reply's response_done, which is
        generation end, about 8 s before that line finished playing: the next
        line was generated and queued behind it and began 0.0-0.2 s after it
        on the page (26 handoffs at 0.0 s in s_1790278989_77ee7e). That reads
        as characters talking over each other (#48), and it left the
        participant no opening (#24).

        "Finished playing" is the turn cue's reading (_heard_to_end), and the
        silence counts from the later of the page's play_end ack and the
        playback clock, so it is silence the participant heard. The grant
        comes only then, so on the page the gap is FOLLOWUP_GAP_S plus that
        reply's own time to first audio: starting it sooner would mean
        holding a live reply's audio back in the runner, which nothing here
        does. The turn cue stays shut throughout, as the floor is held.

        The participant takes the floor with a line the director will route
        on: one accepted during the wait, or earlier and still unrouted (it
        came after this turn was routed and is queued as the next one). Their
        voice in the gap, a turn of theirs being closed, or its transcript
        still owed by the scribe (a commit of the last ROUTE_TRANSCRIPT_WAIT
        with no transcript yet, on the route whose scribe commits its own
        buffer) holds the follow-up rather than dropping it (29b): until that
        line lands, and then it yields; or until nothing is held any more,
        and then the gap is waited for again, counted from the end of their
        sound too. 29a yielded to the VAD at once, and to any accepted line,
        so a cough or a laugh in the gap (suppressed as no_speech), or a
        "Yeah." too short for the director, dropped the rest of the director's
        sequence and left the room silent; and it granted the follow-up while
        a line that ended in the gap was still being transcribed, so the
        character talked past it (#24). Not the VAD alone while the line
        before is still playing: the participant's speakers can open it on
        the character's own voice, and a real interjection over a line is the
        barge-in's, which stops the line and so opens the gap at once. Below
        0, FOLLOWUP_GAP_S grants as soon as the previous reply ends, as
        before 29a."""
        gap = _realtime.followup_gap_s()
        if gap < 0:
            return "participant_speaking" if self.vad.speaking else None
        wait_s = float(os.getenv("ROUTE_TRANSCRIPT_WAIT", "6"))
        why, sound_at = "user_turn", 0.0   # sound_at: the participant's, heard
        while not self._closed and self.room is room:
            if self._unrouted_user_texts:
                return why
            now = time.time()
            heard = self._heard_to_end(now)
            scribe = room.scribe
            if heard and self.vad.speaking:
                why, sound_at = "participant_speaking", now
            elif self._participant_turn_closing:
                sound_at = now
            elif getattr(self, "_speech_checks_pending", 0):
                # A line of theirs is being heard again (_speech_check;
                # pipeline 2026-09-30a): held like one the scribe still owes,
                # until it is written (and yields) or suppressed.
                pass
            elif heard and not (getattr(scribe, "owns_input_buffer", False)
                                and scribe.awaiting_transcript(wait_s)) and (
                    now - max(self._play_cursor, self._heard_end_at, sound_at)
                    >= gap):
                return None
            await asyncio.sleep(0.05)
        return None

    def _heard_to_end(self, now: float) -> bool:
        """Whether every line sent to the page has finished playing there, as
        the turn cue reads it (_turn_cue_blocker's "playing"): past the
        playback clock, and each line that sent audio either acked by the
        page's play_end (which takes it out of _cue_turns) or CUE_ACK_GRACE_S
        past its own modelled end, for a page that never acks."""
        cursor = self._play_cursor or 0.0
        if now < cursor:
            return False
        return not any(
            t["audio"] and now < (t.get("end") or cursor) + self.CUE_ACK_GRACE_S
            for t in (getattr(self, "_cue_turns", None) or {}).values())

    def _take_unrouted(self) -> str:
        """The participant's words for this room turn to route on: every
        utterance recorded since the last routing, merged in order, and then
        forgotten. More than one means they spoke while the floor was held,
        and the record says so (user_turns_merged_for_routing) with each text;
        every one of them is already its own user_turn. ROOM_MERGE_QUEUED_TURNS
        off routes on the latest alone."""
        texts, self._unrouted_user_texts = self._unrouted_user_texts, []
        if len(texts) > 1:
            self.session.store.event(
                "user_turns_merged_for_routing", texts=texts, count=len(texts),
                merged=_realtime.merge_queued_turns(), segment=self.segment,
                interaction=self._interaction_id(),
            )
        return _routing_text(texts)

    def _speculative_route(self, room) -> Optional[dict]:
        """ROOMS, while a participant line is being heard again
        (_speech_check; pipeline 2026-09-30a): ask the director now what it
        would be asked once the line is written, the line's live text after
        the history with that line in it, so a line the check keeps (nearly
        all of them) routes on an answer already on its way. The speculative
        execution of OpenAI's latency guide: the check is a classifier whose
        usual answer is known. None where nothing is asked: the knob is off,
        no line is being checked, or the director would not be asked at all
        (a name in the line, or the lead's first reply). The call has no side
        effect beyond its own fallback note, so an answer thrown away costs
        nothing but the call."""
        line = getattr(self, "_speech_checking_text", None)
        director = getattr(self, "director", None)
        if (not line or director is None or not _speech_check.route_during_check()
                or not _speech_check.enabled()):
            return None
        text = _routing_text(list(self._unrouted_user_texts) + [line])
        lead = getattr(self, "_opening_agent", None)
        if self._named_in(text) is not None or (lead is not None and lead in room.sessions):
            return None
        history = list(self.session.shared_history) + [{"speaker": "user", "text": line}]
        return {"task": asyncio.ensure_future(director.route(history, text)),
                "text": text, "history": _history_key(history),
                "started": time.time()}

    def _named_in(self, text: str) -> Optional[str]:
        """The character the participant addressed by name, if any.

        Match whole tokens, not substrings: a raw `in` test made 'Dan' fire on
        'abundant' and, because direct address overrides the director, seize the
        floor from whoever should have spoken."""
        if not text:
            return None
        # Whole tokens (ours) with last-position-wins (origin/main). Either
        # alone is wrong: a raw substring test made 'Dan' fire on 'abundant',
        # and first-match routed "Sorry Alex, but Jordan, how are you?" to Alex
        # when people address the target LAST.
        #
        # A possessive is not an address (#297, #299): "Priya, what about the
        # timeline for Chris's team?" is to Priya. _norm_speech turns "Chris's"
        # (and "Chris’s") into "chris s", so a name followed by a lone "s" is
        # skipped. That mattered more once the resume hold (#299) joined a
        # paused sentence's halves into one line: last-position-wins then saw
        # "Chris's" in the second half and gave Chris a line meant for Priya.
        #
        # A name that is only talked ABOUT is not an address either (pipeline
        # 2026-11-28a). S4A sim, 2026-11-28: "Priya, I'm not sure the rollout
        # plan works for Dan's team or for Chris." went to Chris four times of
        # four, and a real "Priya, do you agree with Dan?" would have gone to
        # Dan. So the last name wins only among the names the line speaks TO
        # (_speaks_to), sentence by sentence from the end; a line that only
        # mentions names still goes to the last one, as before.
        tokens = _address_tokens(text)
        sentence, s = [], 0
        for t in tokens:
            sentence.append(s)
            if t == ".":
                s += 1
        hits = []  # (position, sentence, spoken to, agent id)
        for a in self._resolve_agents():
            name_tokens = _norm_speech(a.name).split()
            if not name_tokens:
                continue
            n = len(name_tokens)
            for i in range(len(tokens) - n + 1):
                if tokens[i:i + n] != name_tokens:
                    continue
                if i + n < len(tokens) and tokens[i + n] == "s":
                    continue
                hits.append((i, sentence[i],
                             RealtimeVoiceSessionRunner._speaks_to(tokens, i, n),
                             a.id))
        if not hits:
            return None
        for sent in sorted({h[1] for h in hits}, reverse=True):
            spoken_to = [h for h in hits if h[1] == sent and h[2]]
            if spoken_to:
                return max(spoken_to)[3]
        return max(hits)[3]

    # What _speaks_to reads. A name after one of these is the object of the
    # sentence ("works for Chris", "agree with Dan"), not who it is said to.
    _NOT_SPOKEN_TO_AFTER = frozenset((
        "for", "with", "of", "by", "than", "like", "between", "on", "in",
        "at", "as", "against", "without", "about", "from", "to",
    ))
    # ...unless the words before it hand that person the floor.
    _HANDS_OVER = frozenset((
        ("hear", "from"), ("over", "to"), ("back", "to"), ("turn", "to"),
        ("go", "to"), ("talk", "to"), ("what", "about"), ("how", "about"),
    ))
    # Words a sentence can open with before the name it is said to.
    _BEFORE_A_NAME = frozenset((
        "sorry", "hey", "hi", "hello", "okay", "ok", "so", "and", "but", "or",
        "well", "um", "uh", "yeah", "yes", "no", "right", "alright", "all",
        "actually", "thanks", "thank", "you", "oh", "now", "then", "wait",
        "please", "also", "look", "listen",
    ))
    # A name that opens a sentence and is followed by one of these is its
    # subject ("Chris said the 30th"), not who it is said to.
    _SUBJECT_NEXT = frozenset((
        "said", "says", "made", "mentioned", "has", "had", "is", "was",
        "wants", "wanted", "thinks", "thought", "needs", "needed", "told",
        "gave", "raised", "asked", "suggested", "proposed", "took", "got",
        "seems", "sounds", "keeps", "kept", "just", "already", "also",
        "and", "or",
    ))

    @staticmethod
    def _speaks_to(tokens: List[str], i: int, n: int) -> bool:
        """Whether the name at tokens[i:i+n] is somebody the line is said TO
        (_named_in): set off by a comma ("Priya, ...", "..., Dan?"), opening
        its sentence ("Priya did you want to say something?"), closing it
        ("what do you think Chris?"), or handed the floor ("let's hear from
        Jordan"). In stored sessions about one name in five is an address with
        no comma, so the comma alone is not the test."""
        R = RealtimeVoiceSessionRunner
        nxt = tokens[i + n] if i + n < len(tokens) else "."
        prev = tokens[i - 1] if i else "."
        before = []  # this sentence's words up to the name
        j = i
        while j > 0 and tokens[j - 1] != ".":
            j -= 1
            if tokens[j] != ",":
                before.append(tokens[j])
        before.reverse()
        prev_word = before[-1] if before else None
        if nxt == "," and prev_word not in R._NOT_SPOKEN_TO_AFTER:
            return True
        if prev == "," and nxt == ".":
            return True
        if all(w in R._BEFORE_A_NAME for w in before) and nxt not in R._SUBJECT_NEXT:
            return True
        if tuple(before[-2:]) in R._HANDS_OVER or prev_word == "ask":
            return True
        return (nxt == "." and prev_word not in R._NOT_SPOKEN_TO_AFTER
                and prev_word not in ("and", "or"))

    # #297 routing keep. Words that carry nothing on their own, on top of
    # realtime's _FILLERS; a turn that is all filler never keeps
    # (realtime.is_beat_filler), so "Um" or "Okay." still rotates.
    _KEEP_FILLERS = frozenset((
        "um", "uh", "okay", "ok", "yeah", "yep", "so", "well", "mhm", "right",
        "alright", "oh", "hmm", "like",
    ))
    _KEEP_ROOM = ("you guys", "you all", "all of you", "everyone", "everybody",
                  "anyone", "anybody", "team")
    _KEEP_QUESTION = frozenset((
        "what", "why", "how", "when", "where", "which", "whose", "are", "do",
        "did", "can", "could", "will", "would", "is",
    ))

    def _keeps_last_speaker(self, fresh: str, streak: Optional[int] = None,
                            last: Optional[str] = None) -> Optional[str]:
        """Why an unnamed turn stays with the character who just spoke, or
        None (#297). Prod runs no director (DIRECTOR_ROUTE=0), so an unnamed
        turn rotated to the next character in cast order: in Ben's two S3A
        sessions 0 of 41 went back to the one who had just spoken, and on 11
        he was answering them ("No, you didn't... How many cases are you
        doing?" to Alex, answered by Jordan: "That is Alex's workload").

        "answers_their_question": their last line ended on a question the
        participant heard to its end, not one put to the whole room, and the
        turn has a word in it. "question_to_them": three words or more past
        the fillers, and a question or "you"/"your". Never a line to the whole
        room ("you guys", "anyone", "who ..."), never a filler, and at most
        ROOM_KEEP_ADDRESSEE kept turns in a row (`streak` overrides the count,
        for the re-check of a route that already counted itself; `last`
        overrides the last speaker, for the re-check of the route's own).
        Text only: no LLM call."""
        cap = _realtime.room_keep_addressee()
        last = self._last_group_speaker if last is None else last
        streak = getattr(self, "_kept_streak", 0) if streak is None else streak
        if cap <= 0 or not self.is_group() or last is None or streak >= cap:
            return None
        if not fresh or _realtime.is_beat_filler(fresh):
            return None
        line = next((h for h in reversed(self.session.shared_history)
                     if h.get("speaker") != "user"), None)
        if line is None or line.get("speaker") != last:
            return None
        tokens = _norm_speech(fresh).split()
        padded = " %s " % " ".join(tokens)
        # "Who ..." asks the room, after any leading marker too ("Then, who
        # is writing it up?", "So who's taking this?").
        lead = next((t for t in tokens
                     if t not in self._KEEP_FILLERS and t not in _realtime._FILLERS
                     and t not in _realtime._BEAT_MARKERS), "")
        if not tokens or lead in ("who", "whos", "whose") or any(
                " %s " % p in padded for p in self._KEEP_ROOM):
            return None
        content = [t for t in tokens
                   if t not in self._KEEP_FILLERS and t not in _realtime._FILLERS]
        said = (line.get("text") or "").strip()
        said_norm = " %s " % _norm_speech(said)
        cut = getattr(self, "_last_line_cut", None) or {}
        heard = not (cut.get("agent_id") == last and cut.get("cut"))
        if (said.endswith("?") and heard and content
                and not any(" %s " % p in said_norm for p in self._KEEP_ROOM)):
            return "answers_their_question"
        if len(content) >= 3 and (fresh.rstrip().endswith("?")
                                  or content[0] in self._KEEP_QUESTION
                                  or "you" in tokens or "your" in tokens):
            return "question_to_them"
        return None

    # ── director ───────────────────────────────────────────────────────────
    async def _steer(self) -> None:
        """Closed-loop steering between turns.

        The director reviews the transcript and shifts persona knobs; the actor
        is then re-briefed with the updated persona, which is how a stage
        direction reaches a speech-to-speech model that has no separate system
        channel. Steering is one turn behind by construction, the
        participant's words only exist once the model has transcribed them.

        Session.auto_steer() owns the review and swallows its own errors, so a
        steering failure can never break a live encounter.

        This method is also the only code that knows whether a shift reaches the
        actor, so it is what answers set_knob's `delivered`. In a room the answer
        is known before the review even runs and it is always False (see the
        group branch below); in 1:1 it depends on whether a reply is in flight
        when the review comes back, so the shift is written undetermined and
        resolved by the steer_deferred / steer_delivered event that follows it.
        """
        group = self.is_group()
        before = len(self.session.steering_log)
        # False, not None, for a room: nothing in this method re-briefs a room
        # member, so at the moment the controller decides, the shift has reached
        # nobody. It was being recorded exactly like a shift that had landed —
        # in S3 and S4, half the study — so the steering log read as a stimulus
        # history when it was a list of intentions.
        await self.session.auto_steer(delivered=False if group else None)
        if len(self.session.steering_log) == before:
            return  # nothing changed; the current brief still stands
        if group:
            # Room members keep their opening brief; steering shifts are
            # recorded for the log. A blanket re-brief here would have to reach
            # every member at once, including whoever is mid-reply, and a
            # mid-stream session.update silently mutes this bridge. (The probe
            # and the interaction-change re-brief are different: each touches a
            # single member between turns, with no response in flight.)
            #
            # The shifts this review made are already on the record as
            # delivered=False, so the gap is stated where it will be read rather
            # than left to be inferred from the absence of a re-brief. What
            # eventually carries them to a member is the next _brief_member or
            # the interaction-change re-brief, each of which writes its own
            # event; there is no re-brief here to record.
            return
        async with self._brief_lock:
            if self.rt.responding:
                # A steering review can take up to eleven seconds, so it
                # routinely lands in the middle of the NEXT reply. This re-brief
                # is built from _instructions() alone, which never carries a
                # DIRECTOR NOTE, so landing it here replaced the stage direction
                # the record says was delivered — the planted beat's note, still
                # governing the reply in flight — with an unsteered brief, while
                # the stage_direction event stood on disk describing something
                # that was withdrawn before it could govern anything. A
                # session.update mid-response is also the one thing this bridge
                # is documented to swallow the session over. Defer: persona
                # shifts are recorded either way and the next brief carries
                # them.
                self.session.store.event(
                    "steer_deferred", agent_id=self.agent_id,
                    segment=self.segment, reason="response_in_flight",
                )
                # The steering panel shows the shift as made; only this says it
                # has not reached the actor yet. A researcher who has just moved
                # a gear and is watching for the effect otherwise reads the next
                # unchanged turn as the shift having no effect.
                await self._encounter_event(
                    "steer_deferred", agent_id=self.agent_id,
                    detail="a reply was in flight, so this turn's gear shifts "
                           "were not delivered; the next brief carries them",
                )
                return
            instructions = self._instructions()
            if self._pending_direction:
                # A direction that has not been performed yet must survive its
                # own steering pass, or the beat is briefed and then silently
                # un-briefed before the actor ever speaks it.
                instructions += self._director_note(
                    str(self._pending_direction.get("stage_direction") or "")
                )
            acked = await self._deliver_brief(self.rt, instructions)
            # The other half of steer_deferred. Those shifts went out as
            # delivered=None because nothing could know yet; this says they
            # were issued rather than held back, so the two outcomes of a 1:1
            # review are both stated and an analyst never has to read delivery
            # out of an absence.
            #
            # Issued, not received. This event used to be the whole answer, and
            # it was written the instant the send returned — so on a model that
            # acknowledges no mid-session update, which is the model the study
            # is configured for, it asserted a delivery the platform never
            # confirmed. `acked` is what separates the two: True the gateway
            # said so, False it declined to, None this bridge cannot tell. See
            # _deliver_brief.
            self.session.store.event(
                "steer_delivered", agent_id=self.agent_id,
                segment=self.segment, acked=acked,
                shifts=len(self.session.steering_log) - before,
            )

    # ── the researcher's live failure channel ──────────────────────────────
    def _event_t(self) -> Optional[float]:
        """Seconds into the encounter, on the clock events.jsonl already uses.

        The console lines a researcher reads mid-encounter and the rows an
        analyst reads afterwards have to be joinable, and the only shared
        timebase is the store's own started_at. None when there is no store
        clock to read rather than a second, unrelated origin."""
        started = getattr(self.session.store, "started_at", None)
        if not started:
            return None
        return round(time.time() - started, 3)

    async def _encounter_event(self, kind: str, *, agent_id: Optional[str] = None,
                               detail: Optional[str] = None,
                               severity: str = "warn") -> None:
        """Put one mid-encounter failure in front of the watching researcher.

        Until this existed the live channel carried state, transcript and
        steering only, so an encounter whose director was dead, whose steering
        errored every turn and whose planted beats were briefed and never spoken
        looked exactly like a healthy one for the full 7-12 minutes — the one
        window in which a researcher can still intervene in something
        unrepeatable. Every failure was written to events.jsonl and broadcast to
        nobody.

        `kind` is the events.jsonl event type wherever the failure has one, so
        the console and the record name the same thing. `detail` is
        gateway-derived and therefore goes out redacted: this frame leaves the
        process for a browser exactly as the participant's error frames do.
        """
        try:
            await self.session.broadcast({
                "type": "encounter_event",
                "kind": kind,
                "t": self._event_t(),
                "agent_id": agent_id,
                "detail": redact_key(detail) if detail else None,
                "severity": severity,
            })
        except Exception:  # noqa: BLE001
            # Reporting a fault must never become one. broadcast() already drops
            # sockets that have gone away; anything that gets past it belongs to
            # the console, and these calls sit inside the runner's error paths,
            # where raising would cost the encounter the failure was about.
            pass

    def _note_audio_shortfall(self, agent_id: str, text: str,
                              delivered_ms: int,
                              unterminated: bool = False) -> None:
        """Say so when a turn's audio was too short for its own words.

        This is the instrument that was missing, and its absence is why the
        clearest failure in this system was reported by a person wearing
        headphones rather than by anything the platform writes down. A reply
        whose audio stream the gateway abandons mid-cadence — measured at 21 of
        191 live replies on nto.gemini-live-2.5-flash through this gateway, and
        4 of 11 in the worst single encounter — arrives with a COMPLETE
        transcript and 0.4-0.9 s of voice for 7 to 13 words. Every channel this
        study records says that turn was fine: the text is whole, the WAV holds
        exactly what was sent, the event trail has no error in it. The only
        thing that can see the fault is this comparison, between a turn's own
        text and its own delivered audio, and nothing was making it.

        Recorded per turn, because the shape matters more than any single
        instance: one short turn is a glitch, and a third of an encounter's
        turns arriving half-spoken is an encounter that should not be paid for
        or rated. server/voice/turn_audio.scan_events reads exactly these turns
        back out of events.jsonl for whoever is deciding that.

        It is NOT sent to the researcher's live console, and that is a gap
        rather than a decision: the console's strip has a two-way contract with
        static/researcher.html's ENC_EVENT_LABEL map (every kind the server can
        emit needs a label, and every label needs an emitter — both halves are
        enforced by tests/test_final_console.py), and that map was outside the
        change that added this. Adding `agent_audio_short: 'this line was only
        half spoken'` there and an _encounter_event_soon call here is all it
        takes, and it is worth doing: a researcher watching an encounter fill up
        with these is watching an encounter not worth paying for.

        Not raised for interrupted turns (the caller filters those): a
        participant talking over a character is the behaviour two of the
        scenarios exist to score.
        """
        bad = turn_audio.shortfall(text, delivered_ms)
        if not bad:
            return
        self.session.store.event(
            "agent_audio_short", agent_id=agent_id, segment=self.segment,
            audio_ms=bad["audio_ms"], expected_ms=bad["expected_ms"],
            words=bad["words"], delivered_fraction=bad["delivered_fraction"],
            text=text,
            # True: the gateway stopped sending this reply's audio without ever
            # closing the stream, which is a fault upstream of this process and
            # cannot be repaired here. False: everything the gateway sent was
            # relayed, and the shortfall is ours to explain.
            gateway_abandoned_audio=unterminated,
        )

    # A character's own rate needs this much clean speech behind it before
    # heard_text trusts it over HEARD_TEXT_WPM, and is kept inside this band:
    # a whole turn with a long trailing pause would otherwise read as a slow
    # speaker. 140-200 wpm is turn_audio's measured healthy range.
    _RATE_MIN_MS = 10_000
    _RATE_BAND_WPM = (110.0, 230.0)

    def _note_speech_rate(self, agent_id: str, text: str, delivered_ms: int,
                          *, interrupted: bool, cap_truncated: bool) -> None:
        """Add a whole, uncut turn to this character's measured speaking rate
        (words over relayed ms), the calibration _heard_fields uses. Only a
        turn whose audio is a plausible delivery of all of its words counts:
        not interrupted, not cut by the cap, not short by turn_audio's rule,
        at least MIN_WORDS words and 2 s of audio."""
        if interrupted or cap_truncated or delivered_ms < 2000:
            return
        words = turn_audio.word_count(text)
        if words < turn_audio.MIN_WORDS or turn_audio.shortfall(text, delivered_ms):
            return
        rates = getattr(self, "_speech_rate", None)
        if rates is None:
            rates = self._speech_rate = {}
        w, ms = rates.get(agent_id, (0, 0))
        rates[agent_id] = (w + words, ms + delivered_ms)

    def _heard_wpm(self, agent_id: str) -> tuple:
        """(wpm, source) for this character's heard_text estimate."""
        w, ms = (getattr(self, "_speech_rate", None) or {}).get(agent_id, (0, 0))
        if _realtime.heard_text_calibrate() and ms >= self._RATE_MIN_MS and w:
            lo, hi = self._RATE_BAND_WPM
            return min(max(w / ms * 60_000, lo), hi), "encounter"
        return _realtime.heard_text_wpm(), "default"

    def _note_cancelled_output(self, ev: dict) -> None:
        """Keep a cancelled reply's summary for its interrupted turn's
        finalize. Not a frame that trailed the reply's done (`late`): that is
        a scrap after the summary, not the summary."""
        rid = ev.get("response_id")
        if not rid or ev.get("late"):
            return
        d = getattr(self, "_cancelled_summaries", None)
        if d is None:
            d = self._cancelled_summaries = {}
        d[rid] = ev
        while len(d) > 16:
            d.pop(next(iter(d)))

    def _text_from_cancelled_output(self, agent_id: str, text: str,
                                    rid: Optional[str],
                                    delivered_ms: int) -> str:
        """The text of an interrupted turn that played audio and got no
        transcript before the cancel: the words the bridge dropped with the
        cancelled reply's tail (2026-09-23d). Before that the post-cancel
        transcript .done filled such a turn; with it dropped the turn was
        written text="" and transcript_missing, "the character spoke and no
        transcript arrived", while its line sat in cancelled_output_dropped.
        The filling is written down (interrupted_text_from_cancelled_output)
        with the reply id that links the two; `text` is returned unchanged
        whenever it is not empty, nothing played, or nothing was dropped."""
        if text or not rid or delivered_ms <= 0:
            return text
        ev = (getattr(self, "_cancelled_summaries", None) or {}).get(rid)
        if not ev:
            return text
        lines = [t.strip() for t in ev.get("transcripts") or []
                 if isinstance(t, str) and t.strip()]
        recovered = (" ".join(lines) if lines
                     else (ev.get("text") or "").strip())
        if not recovered:
            return text
        self.session.store.event(
            "interrupted_text_from_cancelled_output", agent_id=agent_id,
            segment=self.segment, response_id=rid, text=recovered,
            audio_ms=delivered_ms)
        return recovered

    def _heard_fields(self, agent_id: str, text: str, delivered_ms: int, *,
                      interrupted: bool, cap_truncated: bool) -> dict:
        """generated_text / heard_text for an assistant_turn (fix plan #23
        (b) 6), on the two kinds of turn whose recorded line is not what was
        heard: interrupted (the participant cut in) and cap_truncated (the
        text ran ahead of audio the cap stopped). `text` stays the generated
        line on the turn; these sit beside it so the analysis can choose the
        column raters score. Empty on every other turn, where the two are the
        same line, and on a turn with no text. See turn_audio.heard_estimate
        for what the estimate is and is not."""
        if not text or not (interrupted or cap_truncated):
            return {}
        wpm, source = self._heard_wpm(agent_id)
        est = turn_audio.heard_estimate(text, delivered_ms, wpm)
        return {
            "generated_text": text,
            "heard_text": est["heard_text"],
            "heard_estimate": {
                "basis": "relayed_audio",
                "audio_ms": delivered_ms,
                "heard_words": est["heard_words"],
                "generated_words": est["generated_words"],
                "wpm": est["wpm"],
                "wpm_source": source,
            },
        }

    async def _retry_reply(self, rt, agent_id: str, ev: dict, *,
                           has_floor: bool = True) -> bool:
        """Ask the gateway for a lost reply again, once, or write down why not.

        `ev` is the bridge's response_done carrying `retry_reason`: "truncated"
        (the audio stream stopped short of the reply's own transcript and was
        never closed) or "absent" (the words came and no voice followed for
        AUDIO_ABSENT_S). See server/voice/realtime.py for both detectors and
        for the recipe the retry sends. This method owns the three refusals the
        bridge cannot make, because their facts live here:

          * the floor. In a room a retry is a fresh response.create, and it
            goes only to the character who holds `room.speaking` at this
            instant; if the director moved the floor while the reply was dying,
            the retry is dropped rather than spoken over whoever has it now.
          * the participant. If they are talking when the verdict lands, a
            retry would commit whatever they have said so far as a turn and
            answer it; the reply is finalised as cut off instead, which is what
            their talking over it means anyway.
          * the budget. `retryable` is the bridge's per-turn counter; a second
            failure on the same turn is finalised as truncated by the existing
            detection and the encounter moves on.

        A reply the participant barged in on never arrives here with a reason at
        all — the bridge withholds it for a reply it was told to cancel — so a
        line they chose to cut off is never re-spoken at them.

        Every outcome is recorded: `audio_retry` when the gateway was asked
        again, `audio_retry_suppressed` with `why` when it was not. Both carry
        the abandoned reply's own numbers and text, so a wave can be checked for
        how often this happened and what was lost (tools/encounter_health.py).
        The page is told with `assistant_retry`, which replaces the broken
        reply's audio and caption rather than appending to them — deliberately
        not `assistant_interrupted`, whose handler freezes the caption at what
        was shown, which is the wrong record of a line about to be re-spoken.
        """
        reason = ev.get("retry_reason")
        if not reason:
            return False
        fields = dict(agent_id=agent_id, segment=self.segment, reason=reason,
                      words=ev.get("words"), audio_ms=ev.get("audio_ms"),
                      text=ev.get("text"))
        if ev.get("waited_s") is not None:
            fields["waited_s"] = ev.get("waited_s")
        why = None
        if not ev.get("retryable"):
            # The bridge's own refusal, and it says why: the turn's one retry
            # is spent, the reply is a runaway, or the verdict was overtaken
            # while it was held (the participant was heard, the gateway
            # resumed by itself, a new turn or a barge-in). See
            # voice/realtime.py AUDIO_RETRY_QUIET_S.
            why = ev.get("not_retryable_why") or "already_retried"
        elif self._closed:
            why = "closing"
        elif not has_floor:
            why = "floor_moved"
        elif self.vad.active_within():
            # `speaking` alone has holes a retry fell through live: it comes
            # up 250 ms after a voice starts and drops for 0.3-0.5 s inside an
            # utterance. The hint (any voice-like frame in the last second)
            # is the guard; see SilenceDetector.active_within.
            why = "participant_speaking"
        elif not await self._ask_again(rt, self._retry_nudge_for(ev.get("text"))):
            why = "bridge_refused"
        if why is not None:
            self.session.store.event("audio_retry_suppressed", why=why, **fields)
            return False
        # The prompt the model was given in place of the participant's voice,
        # on the record: the line that follows answers it, not the participant.
        # In a room, with the role it was given (ROOM_NUDGE_ROLE, 10-01a).
        room_fields = ({"nudge_role": getattr(rt, "nudge_role", None) or "user"}
                       if self._memory_effective(rt) else {})
        self.session.store.event(
            "audio_retry", nudge=getattr(_realtime, "AUDIO_RETRY_NUDGE", None),
            **room_fields, **fields)
        if (self.room is not None
                and self._memory_policy(rt)[0] == "replace"):
            # The reply being re-asked keeps its unheard tail in the
            # character's conversation: not one of the cases memory hygiene
            # handles (pipeline 2026-10-01a), and said so rather than silent.
            self._memory_skip(agent_id, ev.get("response_id"), "retry_head",
                              "retry_head")
        # Kept until the retried turn closes, so the outcome can say whether
        # what came back was THIS line again or merely a line.
        self._retry_lost[agent_id] = {"text": ev.get("text") or "",
                                      "words": ev.get("words") or 0,
                                      "reason": reason, "at": time.time()}
        await self._send({"type": "assistant_retry", "agent_id": agent_id})
        return True

    @staticmethod
    async def _ask_again(rt, nudge: Optional[str]) -> bool:
        """rt.retry_response with the quoted-line nudge where the bridge takes
        one; the bare call where it does not (a bridge built before the nudge
        was a parameter, or a test's fake of one)."""
        default = getattr(_realtime, "AUDIO_RETRY_NUDGE", None)
        try:
            takes_nudge = "nudge" in inspect.signature(rt.retry_response).parameters
        except (TypeError, ValueError):
            takes_nudge = False
        if nudge and nudge != default and takes_nudge:
            return bool(await rt.retry_response(nudge=nudge))
        return bool(await rt.retry_response())

    @staticmethod
    def _retry_nudge_for(lost_text) -> Optional[str]:
        """The prompt an audio-absent retry puts in front of the model.

        The bare nudge asks for "it" again, and live the model answered with
        a different, shorter line: Drew's "I sent it because it needs to be
        said. It wasn't getting fixed." came back as "It's been an issue
        twice." (2026-09-14, S1B, 5 words for 13, at 9 s). The words the
        gateway lost the voice of are known — they are on the audio_retry
        event — so the nudge quotes them: the retry then re-speaks the line
        the record already holds instead of replacing it. Left bare for a
        line too long to quote (a runaway is never re-asked anyway)."""
        base = getattr(_realtime, "AUDIO_RETRY_NUDGE", None)
        text = " ".join(str(lost_text or "").split())
        if not base or not text or len(text.split()) > 60:
            return base
        return f"{base} You were saying: \"{text}\""

    async def _reply_missing(self, rt, agent_id: str, ev: dict, *,
                             has_floor: bool = True) -> bool:
        """A reply that was asked for and never began. Ask once more, with a
        prompt, or write down why not.

        The bridge's `reply_missing` (see REQUEST_UNANSWERED_S) arrives after
        ten seconds of nothing behind a commit + response.create. The three
        refusals are _retry_reply's, for the same reasons: the floor may have
        moved in a room, the participant may be talking (in which case they
        are about to prompt the reply themselves), and the turn's one retry
        may be spent. The retry is a user TEXT item (UNANSWERED_NUDGE) and a
        response.create, the one thing measured to draw a reply out of this
        gateway after it has ignored a create; the record carries the prompt
        so a rater can see that the line which follows answers it.

        Returns True when the gateway was asked again.
        """
        fields = dict(agent_id=agent_id, segment=self.segment,
                      interaction=self._interaction_id(),
                      waited_s=ev.get("waited_s"))
        # A reply the gateway named and ended empty says how (the bridge's
        # _undelivered); one that drew no frame at all has none of these.
        for key in ("shape", "response_status", "status_reason",
                    "output_items", "output_tokens"):
            if ev.get(key) is not None:
                fields[key] = ev[key]
        self.session.store.event("reply_missing", **fields)
        why = None
        if not ev.get("retryable"):
            why = "already_retried"
        elif self._closed:
            why = "closing"
        elif self._awaiting_participant:
            # Nothing of theirs is accepted yet: a re-ask would be the
            # character speaking first (pipeline 2026-09-28b).
            why = "awaiting_participant"
        elif not has_floor:
            why = "floor_moved"
        elif self.vad.active_within():
            why = "participant_speaking"
        how = "nudge"
        nudge = getattr(_realtime, "UNANSWERED_NUDGE", None)
        if why is None:
            # The participant's own line first: it is what the gateway failed
            # to answer, and answered, it needs no explaining to a rater. The
            # text nudge stays behind it for a room (no per-member replay
            # buffer) and for a request that had no speech behind it — the
            # scene open, a probe.
            speech = self._replay_speech() if self.room is None else b""
            marker = self._transcripts_arrived
            if speech and hasattr(rt, "replay_input") and \
                    await rt.replay_input(speech):
                # A transcript arriving from here on, before the replay's
                # own, is the original after all (see _record_user_turn).
                self._replay_marker = marker
                how = "replay"
                nudge = None
                fields["replay_ms"] = len(speech) // 32
            elif not await rt.retry_response(nudge=nudge):
                why = "bridge_refused"
        if self._memory_effective(rt) and why is None and how == "nudge":
            # The role the room member's nudge went as (ROOM_NUDGE_ROLE,
            # pipeline 2026-10-01a), where the room runs anything but 30a; a
            # 1:1 record, and a 30a room's, are unchanged.
            fields["nudge_role"] = getattr(rt, "nudge_role", None) or "user"
        self.session.store.event(
            "reply_retry", why=why, asked=why is None, how=how,
            nudge=nudge if why is None else None, **fields)
        # One console line, through the channel the console already labels.
        self._voice_error_soon(
            source="model", agent_id=agent_id, transient=True,
            gateway_text=(
                f"no reply from the gateway after {ev.get('waited_s')}s; "
                + ("asked again" if why is None else f"not asked again ({why})")),
        )
        return why is None

    async def _reconnect_after_gateway_close(self, rt) -> bool:
        """Rebuild a 1:1 session the GATEWAY closed under the encounter.

        _pump returning with the runner neither switching character nor
        closing means the socket ended on the other side — a gateway
        recycling a connection, a session hitting a limit, a stall the
        gateway gave up on. That used to end run(): the participant's socket
        closed behind it, the page put up "connection lost", and Reconnect
        started the part again with a stranger. Twice, and the card hides
        the retry ("couldn't retry"). The participant's socket is fine, so
        keep it: open a fresh session as the same character, with a scene
        note that says the line dropped and what has been said so far, and
        carry on in the same encounter. Bounded by RECONNECT_LIMIT per
        encounter; past it the old ending stands, with an `error` frame that
        the page is right to read as a stated failure.

        A room member's session is not this method's: _rebuild_member rebuilds
        it inside the room, member by member (pipeline 2026-10-14a).

        Returns True when a session is live again behind self.rt.
        """
        limit = int(getattr(_realtime, "RECONNECT_LIMIT", 0) or 0)
        for_replay, self._rebuild_for_replay = self._rebuild_for_replay, False
        if (self._closed or self.room is not None or rt is not self.rt
                or (getattr(rt, "_closing", False) and not for_replay)):
            return False
        if self._reconnects >= limit:
            self.session.store.event(
                "voice_error", where="reconnect", agent_id=self.agent_id,
                message=redact_key(
                    f"the gateway closed the session again; {limit} "
                    "reconnect(s) already spent, ending the encounter"),
            )
            await self._send({
                "type": "error",
                "message": "The connection to the conversation was lost.",
            })
            return False
        attempt = self._reconnects + 1
        self._transitioning = True
        try:
            try:
                await rt.close()
            except Exception:  # noqa: BLE001 - it is already gone
                pass
            self._scene_note = self._reconnect_note()
            new_rt = self._new_session(
                instructions=self._instructions(), voice=self._voice(),
            )
            new_rt.participant_speaking = lambda: bool(self.vad.active_within())
            new_rt.voiced_bar = self.vad.effective_threshold
            try:
                await new_rt.connect()
            except Exception as exc:  # noqa: BLE001
                await new_rt.close()
                self.session.store.event(
                    "voice_error", where="reconnect", agent_id=self.agent_id,
                    attempt=attempt, message=redact_key(str(exc)),
                )
                await self._encounter_event(
                    "voice_error", agent_id=self.agent_id, severity="error",
                    detail=f"reconnect {attempt}: {exc}",
                )
                await self._send({
                    "type": "error",
                    "message": "The connection to the conversation was lost.",
                })
                return False
            self._reconnects += 1
            new_rt.reconnects = attempt
            self.rt = new_rt
            self.vad.reset()
            self._speaking = False
            self._agent_text = []
            self._settling_text = None
            self._settling_late_from = None
            self._settling_stop = None
            self._settling_settled = None
        finally:
            self._transitioning = False
        # The line the participant was saying when the gateway went — the
        # one the old page note told them to say again — goes into the new
        # session before anything else, so the character answers it. Nothing
        # is replayed when they said nothing since the gateway last heard
        # them, and the buffer is spent either way: a fresh socket is not
        # handed a line the old one already answered.
        speech = self._replay_speech()
        if speech and self._awaiting_participant:
            # Nothing of theirs is accepted yet, and a replay is a commit and
            # a response.create: the character answering a line nobody has
            # heard (pipeline 2026-09-28b). They say it again, under the
            # page's start cue.
            self.session.store.event(
                "replay_withheld", reason="awaiting_participant",
                agent_id=self.agent_id, segment=self.segment,
                replay_ms=len(speech) // 32)
            speech = b""
        # NOT cleared here. On 2026-09-18 the gateway dropped the socket twice
        # in seven seconds; the first replay went into a socket that died
        # before answering, and because the buffer was spent on replay the
        # second reconnect could only replay what had been said since, so the
        # first half of the participant's sentence was lost. The buffer is
        # spent when the gateway has demonstrably heard it: its transcription
        # of the participant arrives (see the user_transcript branch), or the
        # character answers (see _finalize_turn). Until then a further drop
        # replays the whole line again.
        self._replay_pending = bool(speech)
        replayed_ms = 0
        if speech and hasattr(new_rt, "replay_input"):
            try:
                marker = self._transcripts_arrived
                if await new_rt.replay_input(speech):
                    replayed_ms = len(speech) // 32
                    self._replay_marker = marker
            except Exception as exc:  # noqa: BLE001 - the session stands
                self.session.store.event(
                    "voice_error", where="replay", agent_id=self.agent_id,
                    message=redact_key(str(exc)))
        self.session.store.event(
            "realtime_session_reconnected", agent_id=self.agent_id,
            agent_name=self.agent.name, attempt=attempt, segment=self.segment,
            interaction=self._interaction_id(), for_replay=for_replay,
            replayed_ms=replayed_ms,
        )
        if replayed_ms:
            self.session.store.event(
                "participant_turn_replayed", agent_id=self.agent_id,
                segment=self.segment, replay_ms=replayed_ms, attempt=attempt,
            )
        await self._encounter_event(
            "voice_error", agent_id=self.agent_id, severity="warn",
            detail=f"the gateway closed the session; reconnected as "
                   f"{self.agent.name} (attempt {attempt} of {limit})",
        )
        await self._send({"type": "voice_notice", "kind": "reconnected",
                          "agent_id": self.agent_id, "attempt": attempt,
                          "replayed": bool(replayed_ms)})
        return True

    # ── room members the gateway closed (pipeline 2026-10-14a) ─────────────
    #
    # The 1:1 rebuild above, for a room. A member whose session the gateway
    # closed used to leave the room for good: GroupRoom dropped it and every
    # later turn rotated to whoever was left. A gateway restart (WebSocket
    # 1012, "service restart") closes every member at once, and the S4A sim on
    # 01f10f0 (2026-10-14) lost all three at 154.7 s and wrote the next 39
    # participant turns as group_turn_no_members: nobody answered for the
    # remaining 565 s. Now the member is rebuilt as the same character, with
    # its voice and its brief, and given the room's conversation as that
    # character was left holding it (_room_heard): the participant's lines,
    # its own lines as room memory (10-01a) left them in its conversation,
    # and its colleagues' lines as it was told them. So a rebuilt character
    # keeps nothing the participant did not hear, as the session it replaces
    # kept nothing. Then it is put back in the room, and a floor holder that
    # went before any of its reply was heard is given the floor again.
    # ROOM_RECONNECT_LIMIT bounds it per member and encounter. The scribe, the
    # room's participant channel, is not touched.

    # How long a room turn, or an interaction boundary, waits for a member
    # being rebuilt (connect, seed) before going on without it.
    _REBUILD_WAIT_S = 10.0
    # Between two connect attempts for one member.
    _REBUILD_BACKOFF_S = 1.0
    # The most of the conversation a rebuilt member is seeded with, in lines:
    # a twelve-minute room is about ninety, and text is a small fraction of
    # the participant audio the old conversation held.
    _SEED_MAX_LINES = 120
    # Off the gpt route, the recap in the brief: as many lines as that.
    _RECAP_LINES = 12

    def _note_room_line(self, agent, text: str, response_id: Optional[str],
                        plan: dict) -> None:
        """A finished line, as the room's characters hold it (_room_heard):
        what the speaker's own conversation kept of it (`kept`: the line, the
        heard words, or nothing) and what its colleagues were told (`told`),
        per the memory plan. Called with nothing awaited between the plan and
        the tell that follows it, so a member rebuilt meanwhile is seeded this
        line or told it, never both and never neither."""
        heard = getattr(self, "_room_heard", None)
        if heard is None or getattr(self, "room", None) is None or not text:
            return
        memory = plan.get("memory")
        kept = (None if memory == "deleted"
                else plan.get("mem_text") if memory == "replaced" else text)
        told = plan.get("told_text") if plan.get("told") != "none" else None
        RealtimeVoiceSessionRunner._room_heard_append(self, {
            "speaker": agent.id, "name": agent.name, "rid": response_id,
            "text": text, "kept": kept or None, "told": told or None})

    def _note_room_user_line(self, text: str,
                             spoken_at: Optional[float], *,
                             room_sequence: Optional[int] = None,
                             to_director: bool = True) -> Optional[int]:
        """An accepted participant line, in the room's conversation; its
        number there (`seq`), or None outside a room."""
        if getattr(self, "_room_heard", None) is None or \
                getattr(self, "room", None) is None or not text:
            return None
        seq = RealtimeVoiceSessionRunner._room_heard_append(
            self, {"speaker": "user", "text": text, "spoken_at": spoken_at,
                   **({"room_sequence": room_sequence} if room_sequence else {})})
        hearing = getattr(self.room, "hearing", None)
        if hearing is not None:
            slot = hearing.commits.get(room_sequence)
            if slot is not None:
                slot.text, slot.outcome = text, "accepted"
                slot.route = to_director and not slot.turn.granted
            self.room.enqueue_participant(self._room_heard[-1])
            RealtimeVoiceSessionRunner._wake_routing(self)
        return seq

    def _room_heard_append(self, entry: dict) -> int:
        """One line onto _room_heard, numbered (`seq`), so a rebuild can tell
        the lines that came after its seed was taken however the front of the
        list has been trimmed meanwhile. Text-relay rooms retain the whole
        conversation; other rooms keep twice the seed window."""
        heard = self._room_heard
        seq = (heard[-1].get("seq", 0) if heard else 0) + 1
        heard.append({**entry, "seq": seq})
        if getattr(self.room, "hearing", None) is None:
            del heard[:-2 * RealtimeVoiceSessionRunner._SEED_MAX_LINES]
        return seq

    def _note_room_cut(self, agent_id, rid, heard_text: str, *, cut_mem: str,
                       told_mode: str) -> None:
        """A line cut off after it was written (_memory_after_cut): from now
        on its character keeps, and its colleagues hold, the heard words."""
        for e in reversed(getattr(self, "_room_heard", None) or []):
            if e.get("speaker") == agent_id and rid and e.get("rid") == rid:
                if cut_mem == "replace":
                    e["kept"] = heard_text or None
                if told_mode == "heard":
                    e["told"] = heard_text or None
                return

    async def _tell_late_line(self, text: str, spoken_at: Optional[float],
                              seq: Optional[int] = None) -> None:
        """A participant line that began before a rebuilt member was back in
        the room, and was written after it was seeded: the member heard none,
        or only the end, of its audio, so it is told the line as the seed
        would have told it. Not a line that is in what it was given (`seq`
        at or under _member_seeded_seq): the line's own write can outlast a
        whole rebuild, which then seeded it already."""
        room = getattr(self, "room", None)
        seated = getattr(self, "_member_seated_at", None) or {}
        if room is None or not text or spoken_at is None or not seated:
            return
        given = getattr(self, "_member_seeded_seq", None) or {}
        for aid, at in list(seated.items()):
            # Strictly before: a line begun on the very tick the member was
            # seated (a coarse clock reads both the same) reached it as audio.
            if spoken_at >= at:
                continue
            if seq is not None and seq <= given.get(aid, 0):
                continue
            rt = room.session_for(aid)
            seed = getattr(rt, "seed_item", None)
            if seed is None or not is_openai_realtime(getattr(rt, "model", "") or ""):
                continue
            try:
                sent = await seed("user", text)
            except Exception:  # noqa: BLE001 - never the participant's turn's cost
                sent = None
            self.session.store.event(
                "room_member_line_late", agent_id=aid, text=text,
                sent=sent is not None, segment=self.segment)

    def _rebuilding_stand_in(self, agent_id):
        """While a member is being rebuilt the room holds no session for it;
        room memory's policy for its lines is still its room's model's, and
        this is what that policy is read from (_memory_policy reads `model`)."""
        rebuilds = getattr(self, "_member_rebuilds", None) or {}
        room = getattr(self, "room", None)
        if room is None or agent_id not in rebuilds:
            return None
        return types.SimpleNamespace(model=getattr(room, "model", "") or "")

    def _member_stream_ended(self, agent, rt, *, why: Optional[str],
                             fatal: bool = False) -> None:
        """A member pump's stream ended and nobody cancelled the pump.

        It is the gateway closing the member's socket when the bridge said so
        (its terminal error: `why`) or the room had already found the member
        deaf and dropped it. A pump of a session the member no longer has (it
        was rebuilt) is not, and nor is a replay that simply runs out."""
        room = getattr(self, "room", None)
        if self._closed or room is None:
            return
        if not any(getattr(a, "id", None) == agent.id
                   for a in (getattr(room, "agents", None) or [])):
            return
        sessions = getattr(room, "sessions", None)
        if not isinstance(sessions, dict):
            return
        current = sessions.get(agent.id)
        if current is not None and current is not rt:
            return
        lost = getattr(room, "lost", None) or {}
        if why is None and agent.id not in lost:
            return
        self._on_member_lost(agent.id, rt, why or lost.get(agent.id) or
                             "the member's event stream ended", fatal=fatal)

    def _on_room_channel_lost(self, channel_id: str, why: str) -> None:
        """GroupRoom's on_lost: the room found a channel deaf, a send to a
        socket the gateway closed. A member is rebuilt; the scribe keeps the
        handling it has (_pump_scribe and the scribe watchdog), untouched."""
        if channel_id == SCRIBE_ID or self._closed:
            return
        room = self.room
        rt = (getattr(room, "lost_sessions", None) or {}).get(channel_id)
        if room is None or rt is None:
            return
        self._on_member_lost(channel_id, rt, why)

    def _on_member_lost(self, agent_id: str, rt, why: str, *,
                        fatal: bool = False) -> None:
        """One member's session went under a live room: taken once per
        session (the pump's end and the room's _went_deaf both say it).

        What the loss does at once, before any rebuild: the member leaves the
        room, so nothing is granted, told or fanned to a socket that is gone.
        A floor holder whose reply had not begun to reach the page releases the
        floor, and the turn waiting on it gives it the floor again once it is
        back (_regrant_after_drop); one whose reply had begun has that reply
        closed by the bridge's own interrupted done, as before, and it is not
        asked again, as a 1:1 reply cut by a drop is not. A reply it was
        holding (suppressed) was never played and was in the conversation that
        went away: it is dropped, and is in nothing the new session is given;
        the rest of its pump state (the playback clock of a line its socket
        went in the middle of) is left for that line's finalize, and the new
        session starts from a fresh one when it is seated. Then the rebuild,
        or, at the limit, the member is gone for good.

        At ROOM_RECONNECT_LIMIT 0 nothing here runs: the member is left to
        10-01a's handling (in the room until a send to it fails)."""
        room = self.room
        lost = self._lost_sessions
        limit = _realtime.room_reconnect_limit()
        if room is None or limit <= 0 or any(s is rt for s in lost):
            return
        lost.append(rt)
        del lost[:-16]
        agent = next((a for a in (getattr(room, "agents", None) or [])
                      if a.id == agent_id), None)
        if agent is None:
            return
        sessions = getattr(room, "sessions", None)
        if isinstance(sessions, dict) and sessions.get(agent_id) is rt:
            sessions.pop(agent_id, None)
            for book, value in (("lost", why), ("lost_sessions", rt)):
                if isinstance(getattr(room, book, None), dict):
                    getattr(room, book)[agent_id] = value
        holder = getattr(room, "speaking", None) == agent_id
        unanswered = holder and not self._floor_reply_began
        if unanswered:
            # For the turn waiting on a grant to THIS session (see
            # _regrant_after_drop); nothing else will release it, as there is
            # no reply to finalize.
            self._dropped_unanswered[agent_id] = rt
            self._response_done.set()
        st = self._member_states.get(agent_id)
        held = None
        if st is not None and st.mode in ("holding", "held_done"):
            held = {"response_id": st.hold_id or getattr(st, "memory_rid", None),
                    "text": st.held_text()}
        if st is not None and st.mode in ("holding", "held_done", "discarding"):
            st.drop("member_lost")
            st.refused = False
        attempts = self._member_reconnects.get(agent_id, 0)
        floor = "unanswered" if unanswered else ("answered" if holder else None)
        self.session.store.event(
            "room_member_dropped", agent_id=agent_id, agent_name=agent.name,
            segment=self.segment, interaction=self._interaction_id(),
            why=redact_key(str(why)), floor=floor, held_reply=held,
            attempts=attempts, limit=limit)
        if fatal or attempts >= limit:
            self._member_gone(agent_id, reason="fatal" if fatal else "limit",
                              why=why, attempts=attempts, limit=limit, rt=rt)
            return
        task = asyncio.ensure_future(
            self._rebuild_member(agent_id, rt, why, floor=floor))
        self._member_rebuilds[agent_id] = task
        task.add_done_callback(
            lambda t, aid=agent_id: self._on_rebuild_done(aid, t))

    def _on_rebuild_done(self, agent_id: str, task: asyncio.Task) -> None:
        if self._member_rebuilds.get(agent_id) is task:
            self._member_rebuilds.pop(agent_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self.session.store.event(
                "voice_error", where="room_reconnect", agent_id=agent_id,
                message=redact_key(str(exc)))
            self._encounter_event_soon(
                "voice_error", agent_id=agent_id, severity="error",
                detail=redact_key(f"room_reconnect: {exc}"))

    def _member_gone(self, agent_id: str, *, reason: str, why: str,
                     attempts: int, limit: int, rt=None) -> None:
        """A member that will not be rebuilt: the limit is spent, the gateway
        refused the reconnects, or it refused the session itself (`fatal`, a
        voice it does not know, which a rebuild would only repeat). The room
        goes on with whoever is left, as it always did; when that is nobody,
        the participant is told, as a 1:1 encounter past its limit is. `rt`,
        the session that went, is closed: nothing else will close it now."""
        notes = getattr(self, "_member_notes", None)
        if notes is not None:
            notes.pop(agent_id, None)
        if rt is not None:
            self._spawn_console_frame(rt.close())
        room = self.room
        agent = next((a for a in (getattr(room, "agents", None) or [])
                      if a.id == agent_id), None)
        name = getattr(agent, "name", agent_id)
        self.session.store.event(
            "room_member_lost", agent_id=agent_id, agent_name=name,
            reason=reason, why=redact_key(str(why)), attempts=attempts,
            limit=limit, segment=self.segment,
            interaction=self._interaction_id())
        self.session.store.event(
            "voice_error", where="room_reconnect", agent_id=agent_id,
            message=redact_key(
                f"the gateway closed {name}'s session; not rebuilt ({reason}, "
                f"{attempts} of {limit} reconnect(s) spent): {name} has left "
                "the room"))
        self._encounter_event_soon(
            "voice_error", agent_id=agent_id, severity="error",
            detail=f"{name} has left the room: the gateway closed the session "
                   f"and it was not rebuilt ({reason})")
        coming = any(not t.done() for aid, t in self._member_rebuilds.items()
                     if aid != agent_id)
        if (room is not None and not getattr(room, "sessions", None)
                and not coming and not self._room_lost_said):
            self._room_lost_said = True
            self.session.store.event(
                "room_members_lost", segment=self.segment,
                interaction=self._interaction_id())
            self._spawn_console_frame(self._send({
                "type": "error",
                "message": "The connection to the conversation was lost.",
            }))

    def _member_reconnect_note(self, agent, *, recap: bool) -> str:
        """The scene note a rebuilt member opens under: the same meeting,
        already in progress, as a rebuilt 1:1 session's _reconnect_note says.
        On the gpt route the conversation so far is in the new session itself
        (_seed_member); elsewhere it is recapped here, from what this
        character holds of it, as the 1:1 note recaps. Spent after one reply,
        like every scene note."""
        note = (
            "\n\nSCENE: The line dropped for a moment and is back. This is the "
            "same meeting, already in progress: do not greet anyone again, do "
            "not restart, do not mention the drop; carry on from where it was."
        )
        if not recap:
            return note + " What has been said so far is in this conversation."
        lines = []
        for e in (self._room_heard or [])[-self._RECAP_LINES:]:
            speaker = e.get("speaker")
            if speaker == "user":
                who, what = "Them", e.get("text")
            elif speaker == agent.id:
                who, what = "You", e.get("kept")
            else:
                who, what = e.get("name") or speaker, e.get("told")
            what = str(what or "").strip()
            if what:
                lines.append(f"- {who}: {what}")
        if lines:
            note += " What has been said so far, most recent last:\n" + "\n".join(lines)
        return note

    async def _settle_finalizes(self) -> None:
        """Let the turns still being written finish, within the transcript
        grace: a rebuilt member is seeded with the room's conversation, and
        the reply its socket went in the middle of is the last line of it."""
        tasks = [t for t in list(getattr(self, "_finalize_tasks", ()) or ())
                 if not t.done()]
        if not tasks:
            return
        grace = float(os.getenv("TRANSCRIPT_GRACE_SECONDS", "3"))
        await asyncio.wait(tasks, timeout=grace + 1.0)

    async def _seed_member(self, agent_id: str, rt, entries: List[dict]):
        """Give a rebuilt member the room's conversation as it held it, as
        items of its new conversation (gpt route; see RealtimeVoiceSession
        .seed_item): a participant line as a user item, its own line as what
        its conversation kept (an assistant item, which then stands for that
        reply, adopt_seeded_reply), a colleague's line as the told note it was
        given (remembered for a correction, GroupRoom.note_told). A line it
        kept nothing of, or was told nothing of, is not given. Returns what
        went, and the (speaker, reply) of each told note remembered."""
        seed = getattr(rt, "seed_item", None)
        out: List[dict] = []
        keys: set = set()
        if seed is None:
            return out, keys
        room = self.room
        remember = (getattr(rt, "track_items", False)
                    and _realtime.room_told_text() == "heard")
        for e in entries:
            speaker = e.get("speaker")
            told = None
            if speaker == "user":
                kind, role, text = "participant", "user", e.get("text") or ""
            elif speaker == agent_id:
                kind, role, text = "own", "assistant", e.get("kept") or ""
            else:
                told = e.get("told") or ""
                kind, role = "told", "user"
                text = (GroupRoom._told_note(e.get("name") or speaker, told)
                        if told else "")
            if not text:
                continue
            try:
                iid = await seed(role, text)
            except Exception:  # noqa: BLE001 - the socket is gone; said below
                iid = None
            if iid is None:
                out.append({"kind": kind, "speaker": speaker, "text": text,
                            "sent": False})
                break
            rid = e.get("rid")
            if kind == "own" and rid and iid:
                adopt = getattr(rt, "adopt_seeded_reply", None)
                if adopt is not None:
                    adopt(rid, iid)
            if kind == "told" and rid and iid and remember and room is not None:
                note = getattr(room, "note_told", None)
                if note is not None:
                    note(speaker, rid, agent_id, iid, told)
                    keys.add((speaker, rid))
            out.append({"kind": kind, "speaker": speaker, "text": text,
                        "item_id": iid or None,
                        **({"response_id": rid} if rid else {})})
        return out, keys

    async def _tell_recap_tail(self, agent, rt, entries: List[dict]) -> List[dict]:
        """Off the gpt route, the lines finished after a rebuilt member's
        recap was written: a colleague's is told to it the way the room tells
        any (GroupRoom.tell's note), where the family takes a colleague's line
        as text at all (relays_colleagues_as_text: native-audio). Not a
        participant line: on these routes a member hears the participant's
        audio, and there is no measured frame for telling it one it missed.
        Returns what was told, in _seed_member's shape."""
        out: List[dict] = []
        if not relays_colleagues_as_text(getattr(rt, "model", "") or ""):
            return out
        for e in entries:
            speaker, told = e.get("speaker"), e.get("told") or ""
            if speaker in ("user", agent.id) or not told:
                continue
            note = GroupRoom._told_note(e.get("name") or speaker, told)
            failures = getattr(rt, "send_failures", 0)
            try:
                await rt.inject_text(note)
                sent = (getattr(rt, "ws", True) is not None
                        and getattr(rt, "send_failures", 0) == failures)
            except Exception:  # noqa: BLE001 - said on the record below
                sent = False
            out.append({"kind": "told", "speaker": speaker, "text": note,
                        "item_id": None, **({} if sent else {"sent": False})})
        return out

    async def _reconcile_seed(self, agent_id: str, rt, seeded: List[dict]) -> None:
        """What the room's conversation says now, against what a rebuilt
        member was given, line by line: a cut decided while the seed was
        going out (the member was not in the room, so the cut could not reach
        it) is applied to the seeded item now, as it would have been to the
        session it replaces: its own line replaced by the heard words
        (forget_reply, on the reply the item stands for), a colleague's told
        note corrected (correct_item). Lines the seed did not name by reply
        are left as given."""
        if not getattr(rt, "track_items", False):
            return
        current = {(e.get("speaker"), e.get("rid")): e
                   for e in self._room_heard if e.get("rid")}
        told = getattr(self.room, "_told", None) or {}
        for item in seeded:
            rid, iid = item.get("response_id"), item.get("item_id")
            entry = current.get((item.get("speaker"), rid))
            if not (rid and iid) or item.get("sent") is False or entry is None:
                continue
            try:
                if item["kind"] == "own":
                    now = entry.get("kept") or ""
                    # Not a reply something has already been done to.
                    if now != item["text"] and rt.memory_done(rid) is None:
                        await rt.forget_reply(
                            rid, keep_text=now or None,
                            context=self._memory_context(
                                agent_id, reason="seed_reconciled", why=None,
                                heard_text=now, heard_ms=None, heard_basis=None,
                                generated_text=entry.get("text"), told=None,
                                told_corrected=[]))
                elif item["kind"] == "told":
                    now = entry.get("told") or ""
                    want = (GroupRoom._told_note(entry.get("name") or item["speaker"], now)
                            if now else "")
                    # Not a note the room has already corrected.
                    note = (told.get((item["speaker"], rid)) or {}).get(agent_id) or {}
                    if want != item["text"] and not note.get("corrected"):
                        await rt.correct_item(
                            iid, role="user", text=want or None,
                            context={"kind": "told_correction",
                                     "speaker_id": item["speaker"],
                                     "response_id": rid, "text": now})
            except Exception:  # noqa: BLE001 - memory must never cost the member
                pass

    async def _rebuild_member(self, agent_id: str, old_rt, why: str, *,
                              floor: Optional[str] = None) -> None:
        """Rebuild one room member the gateway closed, inside the encounter.

        Connect a fresh session as the same character, with the voice it was
        speaking with and the brief it would be given now plus a one-reply
        note that the line dropped (_member_reconnect_note). Let the turns
        still being written finish, so the line its socket went in the middle
        of is in the conversation. Seed it with that conversation BEFORE it is
        back in the room (_seed_member), then seat it, give it the lines that
        finished while the seed went out, and give it a pump. A refused
        connect is tried again after _REBUILD_BACKOFF_S while the member's
        ROOM_RECONNECT_LIMIT lasts; then the member is gone (_member_gone).
        Every attempt is written down: room_member_reconnected, or a
        voice_error where room_reconnect per refused attempt."""
        room = self.room
        agent = next((a for a in (getattr(room, "agents", None) or [])
                      if a.id == agent_id), None)
        if room is None or agent is None:
            return
        lost_at = time.time()
        new_rt = None
        seated = False
        attempt = 0
        limit = _realtime.room_reconnect_limit()
        model = getattr(room, "model", "") or ""
        relay = getattr(room, "hearing", None) is not None
        items = is_openai_realtime(model) or relay
        try:
            try:
                await old_rt.close()
            except Exception:  # noqa: BLE001 - it is already gone
                pass
            voice = getattr(old_rt, "voice", None) or None
            if not items:
                # Off the gpt route the conversation is the recap in the
                # brief, which is read at connect and never again: the reply
                # its socket went in the middle of is finished first, so the
                # recap has it.
                await self._settle_finalizes()
                if self._closed or self.room is not room:
                    return
            upto = 0
            while True:
                attempt = self._member_reconnects.get(agent_id, 0) + 1
                self._member_reconnects[agent_id] = attempt
                self._member_notes[agent_id] = self._member_reconnect_note(
                    agent, recap=not items)
                # The last line that recap (or, below, the seed) gives it.
                upto = (self._room_heard[-1].get("seq", 0)
                        if self._room_heard else 0)
                try:
                    new_rt = await room.reopen_member(
                        agent_id, instructions=self._instructions_for(agent),
                        voice=voice)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - written down, then retried or given up
                    new_rt = None
                    self.session.store.event(
                        "voice_error", where="room_reconnect", agent_id=agent_id,
                        attempt=attempt, message=redact_key(str(exc)))
                    self._encounter_event_soon(
                        "voice_error", agent_id=agent_id, severity="error",
                        detail=redact_key(
                            f"reconnect {attempt} of {agent.name}: {exc}"))
                    if (attempt >= limit or self._closed
                            or self.room is not room):
                        if not self._closed and self.room is room:
                            self._member_rebuilds.pop(agent_id, None)
                            self._member_gone(agent_id, reason="connect_refused",
                                              why=str(exc), attempts=attempt,
                                              limit=limit)
                        return
                    await asyncio.sleep(self._REBUILD_BACKOFF_S)
            if self._closed or self.room is not room:
                return
            seeded, keys, truncated = [], set(), None
            if items:
                await self._settle_finalizes()
                if self._closed or self.room is not room:
                    return
                heard = list(self._room_heard)
                upto = heard[-1].get("seq", 0) if heard else 0
                window = heard if relay else heard[-self._SEED_MAX_LINES:]
                truncated = bool(heard) and (len(heard) > len(window)
                                             or heard[0].get("seq", 1) > 1)
                seeded, keys = await self._seed_member(agent_id, new_rt, window)
                if self._closed or self.room is not room:
                    return
            if relay:
                # Not seated yet: neither live delivery nor a grant can reach
                # this instance. Catch up until there is no await between the
                # final snapshot, setting its cursor and seating it.
                while True:
                    if any(s.get("sent") is False for s in seeded):
                        self._member_rebuilds.pop(agent_id, None)
                        self._member_gone(agent_id, reason="seed_failed",
                                          why="cascade room history delivery failed",
                                          attempts=attempt, limit=limit)
                        return
                    later = [e for e in self._room_heard if e["seq"] > upto]
                    if not later:
                        break
                    more, more_keys = await self._seed_member(agent_id, new_rt, later)
                    seeded += more
                    keys.update(more_keys)
                    upto = later[-1]["seq"]
                    if self._closed or self.room is not room:
                        return
                room.hearing.delivery(new_rt).cursor = upto
            # From here to the pump nothing is awaited: the lines that
            # finished after what the member was given are given below, and
            # anything after this reaches it the way it reaches every member.
            later = [e for e in self._room_heard if e.get("seq", 0) > upto]
            room.seat_member(agent_id, new_rt, told_keys=keys)
            seated = True
            self._member_seated_at[agent_id] = time.time()
            # Everything up to here is in what it was given: a participant
            # line of these is not told to it again (_tell_late_line).
            self._member_seeded_seq[agent_id] = (
                self._room_heard[-1].get("seq", 0) if self._room_heard else 0)
            # Its old pump state described the session that went (its
            # playback clock was that line's, for its finalize, settled now).
            self._member_states[agent_id] = _MemberState()
            if self.rt is old_rt:
                self.rt = new_rt
            self._spawn_pump(self._pump_member(agent, new_rt))
            before_seat = list(seeded)
            if later and items:
                more, _ = await self._seed_member(agent_id, new_rt, later)
                seeded += more
            elif later:
                seeded += await self._tell_recap_tail(agent, new_rt, later)
            if items and before_seat:
                # A cut decided while the seed was going out changed what the
                # character keeps of a line it was just given: put that right
                # in the new conversation as on the old one. Only the lines
                # given before the seat: a cut after it reaches the member
                # the way it reaches every member.
                await self._reconcile_seed(agent_id, new_rt, before_seat)
            counts = {k: sum(1 for s in seeded if s["kind"] == k
                             and s.get("sent", True))
                      for k in ("participant", "own", "told")}
            self.session.store.event(
                "room_member_reconnected", agent_id=agent_id,
                agent_name=agent.name, attempt=attempt, limit=limit,
                segment=self.segment, interaction=self._interaction_id(),
                why=redact_key(str(why)), floor=floor,
                reconnect_s=round(time.time() - lost_at, 3),
                voice=getattr(new_rt, "voice", None),
                seed_route="conversation_items" if items else "brief_recap",
                seeded=counts,
                seed_failed=any(s.get("sent") is False for s in seeded),
                # Whether earlier lines of the room were left out of the seed
                # (_SEED_MAX_LINES); None for a recap, which is always short.
                seed_truncated=truncated,
                seed=seeded)
            self._encounter_event_soon(
                "voice_error", agent_id=agent_id, severity="warn",
                detail=f"the gateway closed {agent.name}'s session; reconnected "
                       f"in the room (attempt {attempt} of {limit})")
            if floor == "answered":
                # Only for the character the participant was listening to:
                # the others' drops are nothing they could hear, and a holder
                # that had not begun to answer is spoken for where the turn
                # decides whether it answers now (_regrant_after_drop).
                await self._send({
                    "type": "voice_notice", "kind": "reconnected",
                    "agent_id": agent_id, "attempt": attempt,
                    "replayed": False})
        finally:
            if not seated:
                self._member_notes.pop(agent_id, None)
                if new_rt is not None:
                    try:
                        await new_rt.close()
                    except Exception:  # noqa: BLE001 - never seated, never used
                        pass

    async def _await_member_rebuilds(self, room, agent_ids=None) -> bool:
        """Wait, _REBUILD_WAIT_S at most, for members being rebuilt (all of
        them, or `agent_ids`). True when there was one to wait for."""
        tasks = [t for aid, t in list(getattr(self, "_member_rebuilds", {}).items())
                 if (agent_ids is None or aid in agent_ids) and not t.done()]
        if not tasks:
            return False
        await asyncio.wait(tasks, timeout=self._REBUILD_WAIT_S)
        return True

    async def _regrant_after_drop(self, room, agent_id: str, *, why: str,
                                  probing: bool = False):
        """Give the floor again to a member that lost its session holding it
        (`dropped_unanswered`: before any of its reply reached the page) or
        while being granted it (`grant_failed`), once it is back: the room
        twin of the 1:1 reconnect's replayed line, so the character the
        participant spoke to answers what they said. Not when they have said
        something since or are saying it now: that is routed afresh, as a
        follow-up yields. The direction the member was briefed with for this
        turn went to the session that is gone, and goes to the new one first
        (stage_direction_redelivered). The participant is told the line
        dropped here, where it is known whether the character is about to
        answer them (`replayed`), and not before. Returns the grant's session,
        or None when it was not granted again (floor_regrant_skipped says
        why)."""
        dropped = self._dropped_unanswered.pop(agent_id, None) is not None
        if not dropped and agent_id not in self._member_rebuilds:
            return None
        t0 = time.time()
        await self._await_member_rebuilds(room, {agent_id})
        waited = round(time.time() - t0, 3)
        if self._closed or self.room is not room:
            return None
        rt = room.session_for(agent_id)
        skip = None
        if rt is None:
            skip = "member_not_back"
        elif getattr(self, "_unrouted_user_texts", None):
            skip = "participant_spoke"
        elif self.vad.active_within():
            skip = "participant_speaking"
        if skip is not None:
            self.session.store.event(
                "floor_regrant_skipped", agent_id=agent_id, why=why,
                reason=skip, waited_s=waited, segment=self.segment,
                interaction=self._interaction_id())
            if rt is not None:
                await self._send({"type": "voice_notice", "kind": "reconnected",
                                  "agent_id": agent_id, "replayed": False,
                                  "attempt": self._member_reconnects.get(agent_id)})
            return None
        await self._send({"type": "voice_notice", "kind": "reconnected",
                          "agent_id": agent_id, "replayed": True,
                          "attempt": self._member_reconnects.get(agent_id)})
        pending = self._pending_direction or {}
        if pending.get("agent_id") == agent_id and pending.get("stage_direction"):
            agent = next((a for a in self._resolve_agents() if a.id == agent_id),
                         None)
            acked = None
            if agent is not None:
                try:
                    acked = await self._deliver_brief(
                        rt, self._instructions_for(agent)
                        + self._director_note(pending["stage_direction"]))
                except Exception:  # noqa: BLE001 - the grant goes on without it
                    acked = None
            pending["acked"] = acked
            pending["redelivered"] = True
            self.session.store.event(
                "stage_direction_redelivered", agent_id=agent_id,
                trigger_id=pending.get("trigger_id"),
                source=pending.get("source"), acked=acked,
                reason="member_reconnected", segment=self.segment,
                interaction=self._interaction_id())
        self.session.store.event(
            "floor_regranted", agent_id=agent_id, why=why, waited_s=waited,
            segment=self.segment, interaction=self._interaction_id())
        self._response_done.clear()
        return await self._grant(agent_id, **({"probing": True} if probing else {}))

    async def _give_beat_back(self, agent_id: str, spent_idx: int,
                              spent_fired: int, *, probing: bool,
                              reason: str) -> None:
        """Put back a planted beat briefed to a member that never spoke it,
        the way a failed floor grant always has (trigger_undelivered with the
        same `index`, which coverage nets out)."""
        if self._trigger_idx == spent_idx:
            return
        hearing = getattr(getattr(self, "room", None), "hearing", None)
        provisional = False
        if hearing is not None and hearing.active_turn is not None:
            stash = hearing.active_turn.trigger_fired
            provisional = (not probing and stash is not None
                           and stash["index"] == spent_idx)
            hearing.active_turn.trigger_fired = None
        trigger_id = self._fired[-1] if self._fired else None
        self.session.store.event(
            # No firing was recorded for a provisional relay brief. A
            # retraction could otherwise cancel an older matching beat.
            "trigger_deferred" if provisional else "trigger_undelivered", trigger_id=trigger_id,
            interaction=self._interaction_id(), segment=self.segment,
            index=spent_idx, agent_id=agent_id, probing=probing, reason=reason)
        await self._encounter_event(
            "trigger_undelivered", agent_id=agent_id,
            detail=f"{'probe beat' if probing else 'beat'} {trigger_id or '?'} "
                   f"was briefed and never spoken ({reason})",
            severity="info" if provisional else "error")
        self._trigger_idx = spent_idx
        del self._fired[spent_fired:]
        self._pending_direction = None

    def _reconnect_note(self) -> str:
        """The scene note a rebuilt session opens under: the same conversation,
        already in progress, with what has been said so far — a fresh socket
        has heard none of it. Spent after one reply, like every scene note."""
        note = (
            "\n\nSCENE: The line dropped for a moment and is back. This is the "
            "same conversation, already in progress: do not greet again, do "
            "not restart, do not mention the drop; carry on from where it was."
        )
        lines = []
        names = {a.id: a.name for a in self.cast}
        for entry in (self.session.shared_history or [])[-8:]:
            speaker = entry.get("speaker")
            if speaker == "user":
                who = "Them"
            elif speaker == self.agent_id:
                who = "You"
            else:
                # Another character's line, labelled as theirs. Every agent
                # line used to be "You", and a session rebuilt after a room
                # (S3C's Rafa one-on-one, live 2026-09-14) opened by saying
                # Bex's line back as its own.
                who = names.get(speaker, str(speaker))
            what = str(entry.get("text") or "").strip()
            if what:
                lines.append(f"- {who}: {what}")
        if lines:
            note += " What has been said so far, most recent last:\n" + "\n".join(lines)
        return note

    def _retry_head_if_empty(self, agent_id: str, text: str, retried: bool):
        """The text to record for a retried turn that closed with none.

        A barge-in on a reply being re-asked for finalises the buffer the
        retry emptied, so the turn was written as text="" and flagged
        transcript_missing - the flag that tells a rater "audio played, its
        text was lost" - although the participant had seen (and heard the
        first beat of) the lost line. Record that line instead, marked
        `retry_head` so it is not read as a delivery. Only for a turn with
        nothing of its own: a retried line that arrived, however short, is
        the turn."""
        if text or not retried:
            return text, False
        head = (self._retry_lost.get(agent_id) or {}).get("text") or ""
        return (head, True) if head else (text, False)

    def _note_retry_outcome(self, agent_id: str, text: str, delivered_ms: int,
                            interrupted: bool, unterminated: bool) -> None:
        """Say whether a retried turn brought the lost line back.

        Two questions, answered separately because they fail separately and a
        wave-level number that conflated them overstated the fix once already:

          * `delivered_whole`: the retry's audio stream was closed by the
            gateway, was not cut off, is a plausible delivery of its own words
            by the live detector's rule, and actually contains words and
            audio. An empty turn is NOT whole - turn_audio.shortfall answers
            None for no audio or under four words, and that None was being
            read as "fine".
          * `overlap`: the share of the lost line's words that the retried
            line contains. The retry is prompted by a user text item, and the
            model can answer the prompt instead of repeating itself ("I said
            understood"; or a fresh sentence). `recovered` requires
            RETRY_RECOVERED_OVERLAP of the lost words to be back; the number
            itself is on the event so an analyst can set their own bar.
        """
        lost = self._retry_lost.pop(agent_id, None) or {}
        lost_text = lost.get("text") or ""
        if text == lost_text and delivered_ms == 0:
            # The head put back by _retry_head_if_empty, not a delivery.
            text = ""
        words = turn_audio.word_count(text)
        short = turn_audio.shortfall(text, delivered_ms)
        delivered_whole = bool(words and delivered_ms > 0
                               and not (interrupted or unterminated or short))
        overlap = _word_overlap(lost_text, text)
        recovered = delivered_whole and (
            overlap is None or overlap >= RETRY_RECOVERED_OVERLAP)
        self.session.store.event(
            "audio_retry_outcome", agent_id=agent_id, segment=self.segment,
            recovered=recovered, delivered_whole=delivered_whole,
            overlap=overlap, lost_text=lost_text, lost_reason=lost.get("reason"),
            audio_ms=delivered_ms, words=words,
            interrupted=interrupted, gateway_abandoned_audio=unterminated,
            text=text,
        )

    def _encounter_event_soon(self, kind: str, *,
                              coalesce_key: Optional[str] = None,
                              **fields) -> None:
        """_encounter_event without awaiting the researcher's socket.

        Two kinds of caller, one reason each.

        Synchronous ones — a task done-callback — cannot await at all, and they
        are where a dead pump or a dead group turn is noticed, which is
        precisely what a researcher needs to see. Nothing is scheduled when no
        loop is running, since the frame would then have no socket to reach and
        ensure_future would raise into the callback and lose the store event
        beside it.

        The pumps use it for the other reason. Session.broadcast awaits
        ws.send_json once per attached researcher socket, so awaiting a console
        frame inside _pump's async-for — the loop that also relays agent_audio
        to the participant — puts a researcher's browser on the participant's
        audio path, where a console that has stopped reading its socket
        backpressures the conversation it is watching. A researcher's console
        must never be able to degrade a participant's encounter, so the frame
        leaves as its own task and the pump moves straight to the next event.

        `coalesce_key` names the stream a frame belongs to (one gateway, one
        pump); the burst is that key AND the frame's own message, so two
        different faults on one stream stay two frames. The first frame of a
        burst goes out immediately; identical repeats are counted and reported
        as a single frame when the burst ends
        — see _flush_console_repeats. Audio deltas arrive every few tens of
        milliseconds, so a corrupt stream produced one frame per chunk, and
        researcher.html re-renders the strip on every frame and shows a
        monotonic total: sixty discarded chunks read as sixty separate
        failures, and app.py's ENCOUNTER_EVENT_REPLAY_LIMIT bounds only the
        replay, never the live socket. A console a researcher learns to
        discount is worth less than no console. The per-chunk events.jsonl rows
        are deliberately untouched: the record keeps every occurrence, the
        console shows the shape.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        if coalesce_key is not None:
            # The message is half the key. Keyed on the source alone, a second
            # DIFFERENT fault on the same stream was never shown at all and was
            # counted into a total published against the LAST message's text,
            # under the words "N repeats were kept off the console" — a
            # confident false statement about the data, which is the failure
            # this console exists to catch. Distinct texts are the normal case
            # here, not a corner: the only transient producer in the tree
            # (voice/realtime.py's corrupt-frame branch) quotes binascii, whose
            # message carries the failing chunk's own character count.
            coalesce_key = (coalesce_key, fields.get("detail"))
            burst = self._console_repeats.get(coalesce_key)
            if burst is not None:
                # Already reported for this burst. Count it — the total is what
                # the closing frame carries — and send nothing.
                burst["count"] += 1
                burst["fields"] = fields
                return
            self._console_repeats[coalesce_key] = {
                "kind": kind, "fields": fields, "count": 0,
            }
        self._spawn_console_frame(self._encounter_event(kind, **fields))

    def _spawn_console_frame(self, coro) -> None:
        """Dispatch one console frame as a tracked task.

        Retained in a set (and self-removing on completion) exactly as
        Session.spawn_auto_steer retains its steering tasks, and for the same
        reason: asyncio holds only a weak reference to a task nobody keeps, so
        a bare ensure_future can be collected before it has sent anything. On
        this path that loses a failure report and leaves the console asserting
        health by omission.
        """
        try:
            task = asyncio.ensure_future(coro)
        except RuntimeError:
            # The loop is on its way out (this runs from pump finallys, which
            # is exactly where teardown lands). Reporting a fault must never
            # become one, and a raise here would come out of a `finally` and
            # REPLACE the exception the pump was already carrying — hiding the
            # real failure behind the report of a smaller one. The events.jsonl
            # row for every occurrence is already written either way.
            coro.close()
            return
        self._console_tasks.add(task)
        task.add_done_callback(self._console_tasks.discard)

    def _flush_console_repeats(self, coalesce_key: Optional[str] = None) -> None:
        """Close a burst out with one frame naming how many repeats it stood for.

        Called wherever a burst ends — a reply boundary, a pump ending, a
        terminal error arriving behind a run of survivable ones — because
        suppression that is never totalled is the bug class this file argues
        against everywhere else: a recoverable fault turned into a permanent
        silence. "discarded a corrupt audio frame (x60)" is more useful to a
        researcher than the first frame alone, and very much more useful than
        sixty frames; the point is to report the shape of the fault once, not
        to hide it.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # Nothing to send it on. Keep the counts rather than dropping them,
            # so a later flush on a live loop still reports the burst.
            return
        # Callers name a stream ("model", "room:<id>", "scribe"); the bursts
        # under it are keyed by (stream, message), so one stream ending closes
        # every distinct fault it was carrying.
        keys = ([k for k in self._console_repeats if k[0] == coalesce_key]
                if coalesce_key is not None
                else list(self._console_repeats))
        for key in keys:
            burst = self._console_repeats.pop(key, None)
            if burst is None or burst["count"] < 1:
                # No repeats: the frame already sent said everything there was
                # to say, and a second frame reporting "x1" would be the same
                # inflation by a quieter route.
                continue
            fields = dict(burst["fields"])
            total = burst["count"] + 1
            detail = fields.get("detail") or burst["kind"]
            fields["detail"] = (
                f"{detail} (x{total}; {burst['count']} repeats were kept off "
                f"the console, events.jsonl has every one)"
            )
            self._spawn_console_frame(
                self._encounter_event(burst["kind"], **fields)
            )

    def _voice_error_soon(self, *, source: str, gateway_text: str,
                          transient: bool,
                          agent_id: Optional[str] = None) -> None:
        """The console half of a gateway `error` frame, for all three pumps.

        One helper rather than three copies because the three sit on the same
        audio path and had already drifted: the 1:1 pump throttled its
        PARTICIPANT notice to one per reply and still emitted a console frame
        per chunk, while the room and scribe pumps throttled neither — and a
        room multiplies that by every member in it.
        """
        if not transient:
            # Close any open burst first, so the strip reads in the order the
            # stream actually failed: the discarded chunks, then the fault that
            # ended it. A terminal error is never itself coalesced. Burying one
            # behind a run of survivable ones is exactly the failure the
            # participant-side throttle takes care to avoid, and the console
            # owes the researcher the same care.
            self._flush_console_repeats(source)
        self._encounter_event_soon(
            "voice_error", agent_id=agent_id,
            detail=f"{source}: {gateway_text}",
            # A transient fault is one the session survived (a discarded audio
            # chunk); an error that ended something costs the encounter a turn,
            # so the two must not read the same on a console being scanned at a
            # glance.
            severity="warn" if transient else "error",
            coalesce_key=source if transient else None,
        )

    def _watch_store_for_swallowed_failures(self) -> None:
        """Tee the session store so failures written outside this file are seen.

        Session.auto_steer catches its own exception and writes auto_steer_error
        by design — a steering outage must never break a live encounter — which
        also means _steer cannot tell a review that failed from a review that
        found nothing to change. A steering pass that errors every turn means no
        gears moved for the whole encounter, and that is exactly the kind of
        quiet false success the console exists to expose, so the runner listens
        at the store instead of guessing. Only the types below are forwarded;
        everything else is written through untouched, and the wrapper delegates
        unconditionally so a failure here can never cost the record an event.
        """
        store = self.session.store
        original = store.event
        # A store can only be teed once. Wrapping a wrapper would report the
        # same steering outage twice per turn, and a console whose counts are
        # inflated by its own plumbing is one a researcher learns to discount —
        # which costs more than the strip is worth.
        if getattr(original, "_rf_encounter_tee", False):
            return
        forwarded = {"auto_steer_error": "error"}

        def tee(type_: str, **fields):
            try:
                severity = forwarded.get(type_)
                if severity is not None:
                    self._encounter_event_soon(
                        type_, agent_id=fields.get("agent_id"),
                        detail=fields.get("message"), severity=severity,
                    )
            except Exception:  # noqa: BLE001
                pass
            return original(type_, **fields)

        tee._rf_encounter_tee = True
        store.event = tee

    # ── the turn cue (issue #49) ───────────────────────────────────────────
    # The researchers' decision of 2026-09-28: one neutral cue, the same in
    # 1:1 and in the S3/S4 rooms. "<Name> is speaking" while a character's
    # audio plays, "You can speak now" once the last queued line has FINISHED
    # PLAYING and nothing else is queued or being generated, "Listening..."
    # while the participant speaks. The page draws the first and last from
    # its own audio clock and speech_started; this is the middle one, the
    # only one it cannot know alone. Before it the page said "Your turn" at
    # generation end, 7-17 s before the character stopped in e80fca and more
    # than 1 s early on 24 of 28 turns in 77ee7e. Room pacing is untouched:
    # this says when the floor is open, it does not open it.

    # How long past the server's own model of the end of a line's playback
    # (that line's `end`, from _play_cursor) the page's play_end ack is waited
    # for before the line is taken as played: the ack is the real end
    # (outputLatency, the page's scheduling), and a page that never sends one
    # must not hold the cue shut for ever. Per line, not from the global
    # cursor: one line the page never acks would otherwise hold every later
    # opening until 2 s past whatever line is playing THEN, for the rest of
    # the encounter (review of 850b08e: every turn_open from 207 s to 706 s of
    # s_1790638741_2e022c came 2.0-3.4 s after its line's play_end).
    CUE_ACK_GRACE_S = 2.0
    # A line the page was told of and never told the end of (no
    # assistant_done) stops counting as "being generated" after this long.
    CUE_STALE_S = 60.0

    def _cue_track(self, kind: str, payload: dict, seq: Optional[int]) -> None:
        """Keep the cue's picture of the page's lines, from the frames that
        open and close them (called by _send)."""
        turns = getattr(self, "_cue_turns", None)
        if turns is None:
            return
        now = time.time()
        if kind == "speech_started":
            self._cue_open = False
            return
        if kind == "assistant_started":
            self._cue_open = False
            # An older line that never sent audio and was never closed is not
            # coming back (the page's currentTurn has moved on too). One of the
            # same character's that did send audio is no longer being
            # generated either, whether or not its assistant_done ever comes
            # (a room member's held reply adopted 0.1 s later is announced
            # twice): only its playback is left to wait for.
            agent_id = payload.get("agent_id")
            for old, t in list(turns.items()):
                if not t["audio"]:
                    turns.pop(old, None)
                elif agent_id and t["agent_id"] == agent_id:
                    t["done"] = True
            if seq is not None:
                turns[seq] = {"agent_id": payload.get("agent_id"), "audio": False,
                              "done": False, "at": now}
            self._cue_seq = seq
            return
        cur = getattr(self, "_cue_seq", None)
        agent_id = payload.get("agent_id")
        for s, t in list(turns.items()):
            if s == cur or (kind == "assistant_done" and agent_id
                            and t["agent_id"] == agent_id):
                t["done"] = True
                if not t["audio"]:
                    turns.pop(s, None)      # nothing to play out
        self._cue_seq = None

    def _turn_cue_blocker(self) -> Optional[str]:
        """Why the participant is not (yet) told they can speak, or None."""
        if getattr(self, "_closed", True):
            return "closed"
        vad = getattr(self, "vad", None)
        if (getattr(vad, "speaking", False)
                or getattr(self, "_turn_end_pending_ms", None) is not None
                or getattr(self, "_participant_turn_closing", False)):
            return "participant"
        if getattr(self, "_advancing", False) or getattr(self, "_transitioning", False):
            return "transition"
        now = time.time()
        cursor = getattr(self, "_play_cursor", 0.0) or 0.0
        if now < cursor:
            return "playing"
        for t in (getattr(self, "_cue_turns", None) or {}).values():
            if not t["done"] and now - t["at"] < self.CUE_STALE_S:
                return "generating"
            if (t["done"] and t["audio"]
                    and now < (t.get("end") or cursor) + self.CUE_ACK_GRACE_S):
                return "playing"
        if getattr(self, "_held_call_tasks", None):
            return "generating"
        if self.is_group() or getattr(self, "room", None) is not None:
            room = getattr(self, "room", None)
            if (self._floor.locked() or getattr(self, "_group_turn_tasks", None)
                    or getattr(self, "_group_turn_waiting", False)):
                return "generating"
            if room is not None:
                if room.speaking is not None:
                    return "generating"
                if any(getattr(m, "responding", False)
                       for m in list(room.sessions.values())):
                    return "generating"
            return None
        rt = getattr(self, "rt", None)
        if (getattr(self, "_speaking", False) or getattr(rt, "responding", False)
                or getattr(rt, "autofire_active", False)):
            return "generating"
        return None

    async def _maybe_turn_open(self) -> None:
        """Tell the page the participant can speak now, once per opening:
        after the last line's play_end, at a line that played nothing, on
        the watchdog's tick, and as the encounter opens. Written as
        turn_open, so the cue can be read against turn_timing."""
        try:
            if getattr(self, "_cue_open", True) or self._turn_cue_blocker() is not None:
                return
        except Exception:  # noqa: BLE001 - a cue must never break a turn
            return
        self._cue_open = True
        self.session.store.event(
            "turn_open", segment=getattr(self, "segment", None),
            interaction=self._interaction_id(),
        )
        await self._send({"type": "turn_open"})

    # ── transport helpers ──────────────────────────────────────────────────
    async def _send(self, payload: dict) -> None:
        # The turn clock watches the three frames the page opens and closes
        # its own `currentTurn` on, so its idea of which turn a chunk belongs
        # to is the page's. assistant_started carries the turn number the
        # page's playback acks name. A copy, so a caller's dict is not edited.
        kind = payload.get("type") if isinstance(payload, dict) else None
        if kind == "assistant_started":
            # The floor holder's reply has begun to reach the page: a holder
            # whose session goes after this has a line to close, one whose
            # session goes before it is given the floor again once it is back
            # (_on_member_lost, pipeline 2026-10-14a).
            room = getattr(self, "room", None)
            if (room is not None
                    and payload.get("agent_id") == getattr(room, "speaking", None)):
                self._floor_reply_began = True
        timing = getattr(self, "_timing", None)
        seq = None
        if timing is not None and kind in ("assistant_started", "assistant_done",
                                           "assistant_interrupted"):
            if kind == "assistant_started":
                seq = timing.started(payload.get("agent_id"))
                if seq is not None:
                    payload = {**payload, "turn": seq}
            elif kind == "assistant_done":
                timing.done(payload.get("agent_id"),
                            self._cascade_timings(payload.get("agent_id")))
            else:
                timing.interrupted()
        if kind in ("assistant_started", "assistant_done", "assistant_interrupted",
                    "speech_started"):
            self._cue_track(kind, payload, seq)
        try:
            await self.ws.send_json(payload)
        except Exception:  # noqa: BLE001, client vanished
            self._closed = True
            return
        if kind in ("assistant_done", "assistant_interrupted"):
            # A line that sent the page no audio has nothing to wait for.
            await self._maybe_turn_open()

    def _wake_routing(self) -> None:
        """Wake the group routing wait now (see _route_wake)."""
        wake = getattr(self, "_route_wake", None)
        if wake is not None:
            wake.set()

    def _cascade_timings(self, agent_id: Optional[str]) -> Optional[dict]:
        """The latest reply's step latencies on the cascade
        (CascadeSocket.timings), for turn_timing; None on any other family."""
        try:
            rt = None
            room = getattr(self, "room", None)
            if room is not None and agent_id is not None:
                rt = room.session_for(agent_id)
            if rt is None:
                rt = getattr(self, "rt", None)
            got = getattr(getattr(rt, "ws", None), "timings", None)
            return dict(got) if isinstance(got, dict) else None
        except Exception:  # noqa: BLE001 - instrumentation only
            return None

    def _first_gateway_audio_at(self, agent_id: Optional[str]) -> Optional[float]:
        """When the bridge serving `agent_id` saw its latest reply's first
        audio (RealtimeVoiceSession.first_audio_at), for turn_timing."""
        rt = None
        room = getattr(self, "room", None)
        if room is not None and agent_id is not None:
            rt = room.session_for(agent_id)
        if rt is None:
            rt = getattr(self, "rt", None)
        return getattr(rt, "first_audio_at", None)

    async def _send_bytes(self, payload: bytes) -> None:
        try:
            await self.ws.send_bytes(payload)
        except Exception:  # noqa: BLE001
            self._closed = True
            return
        # The page's current turn now has audio to play out (the turn cue
        # waits for its play_end; see _turn_cue_blocker).
        cue = getattr(self, "_cue_turns", None)
        seq = getattr(self, "_cue_seq", None)
        if cue is not None and seq in cue:
            cue[seq]["audio"] = True
            # Where this line's audio ends: every relay path advances the
            # playback clock for a chunk before sending it, and a chunk only
            # just handed to the page cannot have finished before now.
            cue[seq]["end"] = max(getattr(self, "_play_cursor", 0.0) or 0.0,
                                  time.time())
        # The first chunk of the page's current turn: turn_timing's
        # first_audio_to_client, and the bridge's own first-delta time beside
        # it. Guarded whole, because this runs on the participant's audio path.
        timing = getattr(self, "_timing", None)
        if timing is not None:
            try:
                cur = timing._current
                if cur is not None and cur.get("first_audio_to_client") is None:
                    timing.audio_to_client(
                        self._first_gateway_audio_at(cur.get("agent_id")))
            except Exception:  # noqa: BLE001 - instrumentation only
                pass
