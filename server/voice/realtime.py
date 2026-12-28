"""Speech-to-speech over the Cornell LiteLLM gateway.

Replaces the v1 cascade (Deepgram STT -> text LLM -> ElevenLabs TTS) with a
single realtime session: participant audio goes up, agent audio and both
transcripts come back.

The gateway serves two families of realtime model, and they do not behave the
same. Which one this process talks to is decided by REALTIME_MODEL alone, and
everything that follows from that choice is written down once, in
`REALTIME_FAMILIES` below, rather than scattered through this file as tests on
the model name. Read that table to find out what a family needs; read
`capabilities_for()` to find out which family a model name belongs to.

Gateway notes, verified 2026-08-19 (see docs/migration-plan.md) and re-probed
live on 2026-09-10, one short socket per case:

* Transport is a WebSocket at /v1/realtime?model=...; the WebRTC path is not
  wired up. The upgrade needs HTTP/1.1.
* `session.update` must stay FLAT: instructions, voice, tools, and the two
  per-family keys the table names. Sending `modalities` or the nested GA
  `audio: {...}` block leaves the session alive but permanently mute, with no
  error event. This is the single easiest way to break it, and the reason
  nothing goes into that dict that a family has not been shown to need.
* The commit is what produces a reply, on BOTH families. `response.create` on
  top of it is belt and braces and sometimes collides with the bridge's own
  (see `conversation_already_has_active_response` in `events`). What no family
  does is reply to appended audio alone, so turn detection still lives here, in
  `SilenceDetector`. (The 2026-08-19 note said the commit was inert without an
  explicit `response.create`; on 2026-09-10 a commit with no create at all drew
  a full spoken reply from both families, so that half of it no longer holds.)
* Gemini transcribes the participant without being asked. The gpt family does
  not: without `input_audio_transcription` in the session dict it returns no
  participant transcript at all, which is the study's primary measurement
  channel going quietly missing.
* A voice the model does not know is the worst failure in here, because on one
  family it is invisible. gpt answers it with an `invalid_value` error and then
  discards the WHOLE `session.update` — the actor keeps talking, fluently, as
  the gateway's stock assistant rather than as the character. Gemini answers
  an unknown voice with nothing whatsoever: no `session.updated`, no error, no
  audio, no transcript, a socket that is simply silent for the rest of its
  life. Hence `connect()` refuses a voice that is not on the family's roster
  before it opens the socket, and an `invalid_value` on the voice is fatal.

Because every one of those failure modes is quiet, `events()` holds one rule of
its own: it never ends, and never stops answering, without saying so. A reply
that produces nothing at all is timed out and reported; a reply the gateway
abandons mid-sentence (a stall, an `error` frame, or the socket going away) is
closed out with an `interrupted` `response_done` and then reported; and ANY
other exception out of the loop — a malformed frame, a bug in here — is caught
and reported the same way rather than escaping as a traceback only the server
log would see. The single exception is a socket we closed ourselves, which is
an ordinary end of the pump. A character that has gone silent must leave a mark
an analyst can find, because an encounter that quietly stopped and one that
concluded look identical in the record otherwise.

That contract is now honoured downstream too. The `interrupted` flag on a
synthetic `response_done` is read by both of the runner's finalize spawn sites
(`_pump`/`_pump_member` in server/realtime_voice_session.py) and reaches the
record on the turn itself, as `assistant_turn.interrupted` and on the steering
pair, so a rater comparing a stage direction to the line it produced can tell a
truncated delivery from a bad one. It also clamps that turn's transcript grace
to 1 s, which is all a dead session's transcript is worth waiting for. The
terminal `error` message that follows every truncation still names the
truncation in words: it is the frame the participant's page acts on, and it is
what an analyst reading events.jsonl alone will find first.

`error` events carry `transient: True` when they describe a fault the session
survived intact — one discarded audio chunk, not a lost turn. The runner still
records every one of them, and shows the participant at most one per reply: the
frame reaches the page as "Something went wrong", and audio deltas arrive every
few tens of milliseconds, so a gateway sending a run of malformed frames would
otherwise bury the participant in identical banners mid-conversation.

The same refusal to claim more than happened governs steering.
`update_instructions()` used to return the moment `ws.send()` did, and every
caller wrote "delivered" into the record on the strength of it. On Gemini that
sentence was false: mid-session `session.update` frames are neither
acknowledged nor obeyed there, so a stage direction reached a socket and
nothing beyond it while the steering log filled up with deliveries. It now
returns True only when a `session.updated` frame actually came back, False when
the platform was asked and did not answer, and None when this bridge is in no
position to tell — nobody is draining `events()`, which is the only place an
ack can be seen. Three values, because "not delivered" and "not checked" are
different findings and an analyst has to be able to tell them apart.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import itertools
import json
import math
import os
import re
import struct
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Callable, Optional

import websockets

# Config comes from server.llm so the .env file wins over ambient environment:
# a stray exported variable must not be able to redirect study traffic.
from ..llm import gateway_api_key, gateway_base_url, setting, setting_if_set
from . import transcript_gates as _gates
from .turn_audio import WPM as _WPM
from .turn_audio import shortfall as _audio_shortfall, word_count as _word_count

try:  # audioop was removed in Python 3.13 (PEP 594); fall back to pure Python.
    import audioop  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.13+
    audioop = None


def _rms(pcm: bytes) -> int:
    """Root-mean-square of signed 16-bit mono PCM."""
    if audioop is not None:
        return audioop.rms(pcm, 2)
    n = len(pcm) // 2
    if n == 0:
        return 0
    samples = struct.unpack("<%dh" % n, pcm[: n * 2])
    return int(math.sqrt(sum(s * s for s in samples) / n))


def _ratecv(pcm: bytes, inrate: int, outrate: int, state):
    """Resample signed 16-bit mono PCM, carrying interpolation state between
    chunks. Mirrors the audioop.ratecv contract we rely on; the pure-Python
    path is a streaming linear interpolator with its own opaque state tuple."""
    if audioop is not None:
        return audioop.ratecv(pcm, 2, 1, inrate, outrate, state)
    n = len(pcm) // 2
    if n == 0:
        return b"", state
    samples = struct.unpack("<%dh" % n, pcm[: n * 2])
    if state is None:
        prev, pos = samples[0], 0.0
    else:
        prev, pos = state
    combined = (prev,) + samples  # index 0 == previous chunk's last sample
    step = inrate / outrate
    out = []
    while pos < n:
        i = int(pos)
        frac = pos - i
        a = combined[i]
        b = combined[i + 1]
        val = int(a + (b - a) * frac)
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        out.append(val)
        pos += step
    new_state = (samples[-1], pos - n)
    return struct.pack("<%dh" % len(out), *out), new_state

GATEWAY = gateway_base_url()
MODEL = setting("REALTIME_MODEL", "nto.gemini-live-2.5-flash-native-audio")
# Deliberately no default. "Puck" used to stand here, which made one family's
# voice the answer for both: point REALTIME_MODEL at a gpt model and every
# session would open with a voice that family rejects, and a rejected voice
# takes the character brief down with it. Empty means "whatever this model's
# own roster starts with", which is the only answer that is right either way.
VOICE = setting("REALTIME_VOICE", "")

# "Nobody set this" for RealtimeVoiceSession.turn_detection, distinct from
# None, which is a value the gpt family actually sends.
_UNSET = object()

# The transcriber's placeholder for speech it could not transcribe; see the
# input_audio_transcription branch of events().
_PLACEHOLDER = re.compile(r"\{\s*\}")


# ── what each family of realtime model needs ───────────────────────────────
#
# One row per family, and one place to read. Everything in a row was observed
# on the Cornell gateway on 2026-09-10, one short socket per claim; nothing in
# it is inferred from documentation. The fields are the four questions that
# actually decide whether an encounter works:
#
#   voices                     what the gateway will accept, in the order
#                              characters are cast into. [0] is the default.
#   needs_input_transcription  whether the participant is transcribed only if
#                              the session dict asks for it.
#   needs_turn_detection_null  whether server VAD has to be switched off for a
#                              participant turn to arrive in one piece.
#   honours_session_update     whether a mid-session session.update — the one
#                              and only route every stage direction takes — is
#                              acknowledged and obeyed.
#
# The evidence, per row, is in the row.


# The browser captures and plays 16 kHz; the gateway emits 24 kHz PCM16.
# Defined ABOVE the capability table because a row names an input rate: the
# native-audio route needs 24 kHz in and every other route takes this.
CLIENT_RATE = 16000
# How much of a commit's own audio the bridge keeps for the speech check
# (server/speech_check.py), and on how many unanswered commits at once. A line
# the check hears is short; the commit under it can be long ("The" over 6.9 s
# in s_1790781273_b8b7cc), so the latest 20 s, where it ends.
COMMIT_AUDIO_KEEP_S = 20
COMMIT_AUDIO_TAGS = 4
GATEWAY_OUTPUT_RATE = int(setting("REALTIME_OUTPUT_RATE", "24000"))


from ..reply_trace import attach as attach_reply_trace, context as trace_context, observe
from .cascade import (VOICE_ROSTER as _CASCADE_VOICES, CascadeSocket,
                      stt_model as cascade_stt_model)


class UnknownRealtimeModel(RuntimeError):
    """REALTIME_MODEL names a model no row in the table covers."""


class UnsupportedVoice(ValueError):
    """A voice this model's family will not accept, caught before connecting."""


@dataclass(frozen=True)
class RealtimeCapabilities:
    """One family's row. Frozen: a row is a finding, not a setting."""

    family: str
    voices: tuple
    needs_input_transcription: bool
    input_transcription_model: str
    needs_turn_detection_null: bool
    honours_session_update: bool
    # The connect-time `turn_detection` dict this family was MEASURED to honour
    # for end-of-turn silence, or None where the family gets `turn_detection:
    # null` (or nothing) instead. Applied by the runner and the room to the
    # sessions they open (see RealtimeVoiceSession.turn_detection); a bare
    # session built by nobody in particular still sends the bare payload, so
    # nothing about the two rows above is changed by this column.
    end_of_turn: Optional[dict] = None
    # The runner's OWN end-of-turn silence has to be at least this long on
    # this family, or the runner commits the participant's turn inside the
    # pause the gateway was told to wait through and splits it anyway. 0 means
    # the runner's VAD_SILENCE_MS stands.
    end_of_turn_silence_ms: int = 0

    # ── the columns that came in from origin/main ──────────────────────────
    #
    # Everything below was five separate substring tests on the model name on
    # that branch (input_rate_for_model, autofire_wait_for_model,
    # accepts_text_items, is_openai_realtime, and an `if "native-audio" in
    # model` in give_floor). They are columns here for the reason the rest of
    # this table exists: a model's behaviour should be written down in one
    # place, and adding a model should be adding a row.

    # PCM16 sample rate the bridge expects on the INPUT side. The browser
    # always captures CLIENT_RATE; RealtimeVoiceSession.send_audio resamples
    # when this differs. 24 kHz on native-audio is not a preference: at 16 kHz
    # that route accepts the session and then stays silent forever — no
    # transcription, no reply, no error (2026-09-08, after nine other config
    # variants were tried first). The gpt route is 24 kHz too, and its failure
    # at 16 kHz was quieter still: accepted, answered, and heard 1.5x fast
    # (issue #21, see that row).
    input_rate: int = CLIENT_RATE
    # Seconds to let the bridge start its own reply before asking for one.
    # ~1 s on plain flash, ~3.3 s on native-audio; asking early collides.
    autofire_wait: float = 1.5
    # Whether conversation.item.create with text is accepted on this route.
    accepts_text_items: bool = True
    # Whether a room should relay a colleague's finished line to this member as
    # TEXT instead of fanning that colleague's audio into its input.
    relay_colleagues_as_text: bool = False
    # Rooms use a single scribe and deliver accepted participant words.
    relay_participant_as_text: bool = False
    # Whether give_floor hands this member the floor by injecting a text nudge
    # and asking, instead of padding and committing its audio buffer.
    grant_via_text_prompt: bool = False
    # Whether a ROOM MEMBER on this route may be given tools at all.
    member_tools: bool = True
    # How a held end_conversation call is answered (pipeline 2026-09-28a): the
    # last interaction runs to the ceiling, so a call there is given a
    # function_call_output (TOOL_CALL_CONTINUES) saying the conversation goes
    # on. "request": the output, then a response.create once the reply that
    # made the call is over, because this route answers an output only when
    # asked. None: the call is left unanswered, as before, on a route where
    # sending the output has not been measured.
    tool_output: Optional[str] = None
    # Whether `response.created` on its own is proof the bridge started a reply.
    autofire_at_created: bool = False
    # Whether the session dict may carry a transcription language hint.
    transcription_language_hint: bool = True
    # Whether a participant line that looks like a transcriber's invention
    # (short, another script, or said over a character's playback) is heard
    # again from its own commit's audio before it is written
    # (server/speech_check.py; pipeline 2026-09-30a). Only where the bridge
    # owns the input buffer, since that is where a commit's audio is exactly
    # known (owns_input_buffer): the gpt row.
    participant_speech_check: bool = False
    # Whether the session asks the transcriber for per-token logprobs, which
    # the confidence gate reads (voice/transcript_gates.py; pipeline
    # 2026-11-06a). Only where the key was probed live: the gpt row.
    transcription_logprobs: bool = False
    # Session-level cap on a reply's output tokens (audio tokens included), or
    # None to leave the family's default. Audio costs ~20 tokens per second of
    # voice and the reply's text shares the same budget, so a cap is a length
    # in SECONDS, and a short one cuts the voice mid-word (issue #23). Read it
    # through max_output_tokens_for(), which applies the operator's override.
    max_output_tokens: Optional[int] = None
    # Voices from ANOTHER family that this family will play instead. The
    # scenario bank names Gemini voices; a bank entry is not a typo, and a
    # rejected voice takes the character brief down with it.
    voice_aliases: dict = field(default_factory=dict, compare=False)
    # Which family's column in a scenario's `realtime_voice` map this row casts
    # from. Empty means "its own name". The native-audio row sets it to
    # `gemini-live`: it has the SAME roster, so a character cast as Kore is
    # Kore on both, and asking the bank to write a third identical column for
    # every character in twelve scenarios would be twelve files of duplicated
    # data with twelve chances to disagree with itself. A family that needs its
    # own casting leaves this empty and gets its own column.
    casting_family: str = ""

    @property
    def casting_key(self) -> str:
        return self.casting_family or self.family

    @property
    def default_voice(self) -> str:
        return self.voices[0]

    def accepts_voice(self, voice: str) -> bool:
        return voice in self.voices


REALTIME_FAMILIES = {
    "gemini-live": RealtimeCapabilities(
        family="gemini-live",
        # All eight probed on nto.gemini-live-2.5-flash: session.updated acked
        # and audio came back for every one. The first five are the historical
        # casting order and stay put, so a re-run of an earlier encounter hears
        # the same characters.
        voices=("Puck", "Charon", "Kore", "Fenrir", "Aoede",
                "Leda", "Orus", "Zephyr"),
        # Arrives unasked: the probe never sent the key and still received
        # `conversation.item.input_audio_transcription.completed` with the
        # participant's sentence in it. Asking anyway is a needless risk on the
        # family whose failure mode is a silent mute (see the docstring).
        needs_input_transcription=False,
        input_transcription_model="",
        # Not needed: one appended utterance, one commit, one transcript, one
        # reply. Nothing arrives early and nothing is split.
        needs_turn_detection_null=False,
        # THE finding of this round. Three mid-session session.update frames
        # over two sockets, zero session.updated frames back, no error either;
        # and the actor went on ignoring a direction ("your entire next reply
        # must be the single word banana") that the same frame made a gpt actor
        # obey. The session.update sent at CONNECT is acked, in ~125-250 ms, so
        # the persona does land — it is only re-briefing that does not.
        honours_session_update=False,
        # THE PAUSE SPLIT (2026-09-14, live, hesitant synthetic participant on
        # nto.gemini-live-2.5-flash). A lost participant pauses 700-1300 ms
        # mid-thought; the gateway's default turn detection closes the turn
        # inside that pause (a 600 ms break did not split, 900 ms did), so "I
        # need more context. [900 ms] What do you mean?" arrived as two
        # transcripts and drew two replies, and a trailing-off tail was
        # dropped outright. Connect-time `turn_detection` probed, one short
        # socket per claim (scratchpad PAUSE/out/probe_accept*.json):
        #   server_vad silence 1500 / prefix 300  acked; reply 2.51 s after
        #                                         speech end vs 1.27 s bare —
        #                                         i.e. the window is HONOURED
        #   server_vad silence 2000 / prefix 500  acked; 2.99 s
        #   server_vad silence 3000 / prefix 500  NO session.updated at all:
        #                                         the silent-mute shape
        #   server_vad create_response false      socket closed 1006
        #   type none / semantic_vad              acked, and still auto-fired
        #                                         at ~1.7 s: not honoured
        # 1500 ms is the longest window that leaves the reply latency
        # tolerable and is comfortably past the measured pauses; the runner's
        # own VAD is raised to match (end_of_turn_silence_ms), because with
        # the gateway at 1500 and the runner still committing at 900 the
        # runner became the thing that split the turn.
        end_of_turn={"type": "server_vad", "silence_duration_ms": 1500,
                     "prefix_padding_ms": 300},
        end_of_turn_silence_ms=1500,
        # 16 kHz straight through; this is the route the browser's own capture
        # rate was chosen for.
        input_rate=CLIENT_RATE,
        # ~1 s after silence (origin/main 210fbfc, and consistent with our own
        # give_floor measurements).
        autofire_wait=1.5,
        # Re-probed 2026-09-10 and 2026-09-14 on a FLAT session config: a
        # user-role text conversation.item.create + response.create is accepted
        # and answered, first delta 0.23 s, complete reply. The older finding
        # that a text item closes this socket with 1006 was the 2026-08-19
        # over-specified session config, not the item. Our audio-recovery retry
        # (retry_response) rides on this being True, as the group scene-open
        # did until pipeline 2026-09-28b; do not flip it without re-probing.
        accepts_text_items=True,
        # But colleague audio still goes in as AUDIO here. Our fan-out byte
        # counters (_fanned_since_grant) and give_floor's `heard_something`
        # were measured on this route with the full audio fan-out, and this is
        # the route every one of our group measurements was taken on.
        relay_colleagues_as_text=False,
        # Pad-and-commit is what produces the reply here; on this route it is
        # the COMMIT that draws the second reply, which is why give_floor waits
        # AUTOFIRE_WAIT before it.
        grant_via_text_prompt=False,
        # END_SEGMENT_TOOL stays wired: measured working on this route, and it
        # is how an actor ending a group conversation advances the encounter.
        member_tools=True,
        # A created that never becomes a delta does happen here, and a latched
        # autofire_active mutes the encounter permanently. The delta is the
        # proof on this route.
        autofire_at_created=False,
        # origin/main cabc1dd, verified 2026-09-08 not to mute this route. It
        # is the fix for a transcriber that returned a Russian word and
        # Japanese syllables from an English-speaking participant.
        transcription_language_hint=True,
    ),
    "gemini-live-native-audio": RealtimeCapabilities(
        family="gemini-live-native-audio",
        # THE ROUTE PRODUCTION IS ACTUALLY RUNNING (image df1ab83,
        # actor_model = nto.gemini-live-2.5-flash-native-audio). Everything in
        # this row comes from origin/main's 2026-09-08 work on the deployed
        # service, except where the comment says otherwise. It is a row of its
        # own and not a variant of the gemini-live row because six of the
        # thirteen columns differ, and because without a row of its own
        # family_of() folds it into gemini-live and feeds it 16 kHz -- which is
        # the documented permanent-silence failure.
        #
        # Voices: the same roster, inherited. The native-audio route was
        # verified for 1:1 and group rooms on 5a45420 with the bank's Gemini
        # voices; nothing reported a rejection.
        voices=("Puck", "Charon", "Kore", "Fenrir", "Aoede",
                "Leda", "Orus", "Zephyr"),
        # Not probed separately. Carried over from the gemini-live row, whose
        # behaviour it shares in every respect that WAS probed; the language
        # hint below is what actually makes the transcript arrive in English.
        needs_input_transcription=False,
        input_transcription_model="",
        needs_turn_detection_null=False,
        # NOT PROBED on this route. Carried over as False from gemini-live,
        # which is the conservative answer: False makes steering_is_real false,
        # so the runner records that a stage direction was not acknowledged
        # rather than claiming one was. If someone probes mid-session
        # session.update here and it is acked and obeyed, flip it and say so.
        honours_session_update=False,
        # NOT PROBED on this route. Left at None -- i.e. the runner's own
        # VAD_SILENCE_MS stands, which is the behaviour this route had in
        # production. Setting the gemini-live row's 1500 ms window here would
        # be asserting a probe that was not run, and on THIS family an
        # unhonoured turn_detection is the silent-mute shape.
        end_of_turn=None,
        end_of_turn_silence_ms=0,
        # 24 kHz IN, and this is not a preference. At 16 kHz the route accepts
        # the session and then stays silent forever: no transcription, no
        # reply, no error. Found 2026-09-08 after nine config variants;
        # 24 kHz fixed it immediately. Output is 24 kHz too, confirmed by
        # pitch 179 Hz vs 180 Hz.
        input_rate=24000,
        # Auto-fires ~3.3 s after silence here, against ~1 s on plain flash.
        # 4.5 s is the wait that stops a grant colliding with a reply the
        # bridge had already started.
        #
        # NOT PROBED ON THIS ROUTE: the three audio-recovery bars next door --
        # RESPONSE_STALL_S (45 s), AUDIO_ABSENT_S (8 s) and REPLAY_UNANSWERED_S
        # (4 s). Every one of them was calibrated on plain flash (190 replies,
        # 502 closed replies, six waves) and none of that was re-run here. Two
        # of the three are conservative on any route, so they stand as they are.
        # The third was not: 4 s is less than the 4.5 s directly above, i.e. the
        # replay path would have called a turn lost before this route's own
        # reply is due. _absent_bar floors it by this column for that reason.
        # If this route is what Phase 1 runs, these bars want re-measuring on it.
        autofire_wait=4.5,
        # Accepted -- and the room depends on it (see relay_colleagues_as_text
        # and grant_via_text_prompt). Both sides agree text items work here.
        accepts_text_items=True,
        # Fanning a colleague's audio into a native-audio member confused its
        # turn detection, so the room TELLS it what the colleague said instead,
        # as a parenthesised context note. Measured on the deployed route;
        # this is why GroupRoom.tell exists.
        relay_colleagues_as_text=True,
        # Pad-and-commit yields an EMPTY response here: the route has already
        # consumed the audio with a reply of its own that was dropped. A text
        # nudge plus request_response is the only recipe that wakes it -- the
        # recipe the retired group scene-open was measured on.
        grant_via_text_prompt=True,
        # No tools for room members: this route calls end_conversation
        # constantly and every call is an empty turn. END_SEGMENT_TOOL is
        # therefore NOT available to members here, and a group segment on this
        # route ends the way it did before the tool existed (the director's
        # turn budget and the participant's own exit), not by an actor calling
        # it. That is a real capability loss on the deployed route and it is
        # recorded here rather than hidden: see the per-file record.
        member_tools=False,
        # It emits many empty responses, and a member still generating when the
        # participant speaks never answers the new turn, so knowing a reply has
        # started as early as possible is what the stale-hold cancel needs.
        autofire_at_created=True,
        transcription_language_hint=True,
        # Same roster, same characters, same voices: the scenario bank's
        # `gemini-live` casting IS this family's casting. See casting_family.
        casting_family="gemini-live",
    ),
    "gpt-realtime": RealtimeCapabilities(
        family="gpt-realtime",
        # Verbatim from the gateway's own rejection of "Puck", and spot-checked
        # live on cedar, marin, verse and alloy.
        voices=("alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer",
                "verse", "marin", "cedar"),
        # Without this key: no participant transcript of any kind, on a session
        # that is otherwise perfectly healthy. With {"model": "whisper-1"}:
        # `conversation.item.input_audio_transcription.completed` on every
        # turn. The study measures the participant; this key is the channel.
        needs_input_transcription=True,
        # gpt-4o-transcribe, not whisper-1 (issue #21), language from
        # TRANSCRIPTION_LANG, no prompt, no noise_reduction. Replayed
        # 2026-09-23 at the corrected 24 kHz, 3 repetitions, 32 clips: on the
        # 16 hard windows from the 09-23 sessions whisper-1 wrote words that
        # were not said in 24 of 48 transcripts ("Thank you." for "Casey" and
        # "Priya?", "Silence. Silence. Silence.", "Bye-bye." for "Hi, Riley")
        # and gpt-4o-transcribe in 8 (4 of them "Hi Barley" / "No, that's"
        # misspellings of real words); neither returned nothing where a word
        # was spoken. It is NOT better on pure silence: on digital zeros and
        # room tone it invented in 7 of 12 ("Hello.", "Welcome", once French)
        # against whisper-1's 3, and 3 of its 96 answers were not English
        # despite the language hint. So a commit with no speech in it is still
        # a phantom turn waiting to happen, on either model. 0 failures in 96;
        # ~0.2 s slower to the transcript (median 0.70 s vs 0.51 s). A prompt
        # made it invent MORE (diag track1), hence none; gpt-4o-mini-transcribe
        # answered in Korean with language=en and is not an option.
        # INPUT_TRANSCRIPTION_MODEL=whisper-1 restores the old transcriber.
        input_transcription_model="gpt-4o-transcribe",
        # Server VAD does not merely fire early here, it CUTS THE TURN UP. The
        # same 4.7 s utterance arrived as two participant transcripts ("Hello."
        # / "I want to talk about the missed deadline last week."), an empty
        # response, and two collided response.creates. With turn_detection
        # null: one transcript, one reply.
        needs_turn_detection_null=True,
        # Acked in 381 ms at connect and 38 ms mid-session, and the actor obeyed
        # the direction on its very next reply.
        honours_session_update=True,
        # Server VAD is OFF here (needs_turn_detection_null) and the runner's
        # own detector is the only turn close, so there is no gateway window
        # to match and the gpt path is left exactly as it was.
        end_of_turn=None,
        end_of_turn_silence_ms=0,
        # 24 kHz in (issue #21). This row used to say 16 kHz "straight
        # through", and the bridge did accept the frames, but it READ them as
        # 24 kHz: the gateway's own VAD put a 2.0 s onset at 1332 ms and the
        # input audio-token count came out 2/3 of the true duration (diag
        # track2 ratecheck), so both the transcriber and the actor heard every
        # participant 1.5x fast and about seven semitones high. send_audio
        # resamples the browser's CLIENT_RATE up to this, as it already did
        # for native-audio. Re-measured through send_audio on 2026-09-23: onset
        # at 2004 ms, and 68 input audio tokens for 6.9 s appended (10/s).
        input_rate=24000,
        # Server VAD is off on this family and the bridge only replies on
        # commit, so there is never an auto-fired reply to wait for: every
        # tenth of a second spent here is added straight to the participant's
        # wait (1.5 s per turn on 2026-09-18, on top of the model's own 2.3 s
        # to first audio).
        autofire_wait=0.0,
        # A runaway guard, not a length control (issue #23). 380 was set on
        # 2026-09-18 as "a ceiling near 50 words", but the budget is shared by
        # audio (~20 tokens per second of voice) and the reply's text, so it
        # stopped the voice mid-word at 10.5-14 s and the reply ended
        # status=incomplete with nothing else noticing. 1200 is about a minute
        # of speech; reply length is the brief's job. REALTIME_MAX_OUTPUT_TOKENS
        # overrides it (see max_output_tokens_for).
        max_output_tokens=1200,
        accepts_text_items=True,
        # Server VAD is off on this family, so fanned-in colleague audio no
        # longer fires a reply -- but it does still land in the member's own
        # input buffer and get committed as part of the member's turn. The room
        # tells this family what a colleague said, in text, for the same reason
        # it does on native-audio. This is the behaviour origin/main shipped
        # for the fallback route (accepts_text_items gated it there).
        relay_colleagues_as_text=True,
        # The COMMIT starts the reply on this route; a response.create on top
        # is rejected as an active-response conflict. give_floor commits and
        # books the reply as requested (expect_commit_reply), and asks with a
        # response.create only when nothing has started after
        # ROOM_GRANT_UNANSWERED_S. Until 2026-09-23e this said it did not ask
        # again, and it did, on every grant: the autofire_wait of 0 below
        # ended the wait for a reply before response.created could arrive.
        grant_via_text_prompt=False,
        member_tools=True,
        # A held end_conversation is answered with its function_call_output
        # and then a response.create: the model says nothing after a call
        # until it is asked (s_1790278762_09bcbb, S2A on 2026-09-24c: a call
        # held 1.5 s before the floor, then 140 s with no event at all). See
        # the runner's _answer_held_call.
        tool_output="request",
        # The first audio delta can trail response.created by several seconds
        # here, and a commit + create sent in that gap is rejected. On this
        # route `created` is the signal.
        autofire_at_created=True,
        # input_audio_transcription is required here anyway
        # (needs_input_transcription); the language rides on the same dict and
        # asking for it is harmless (verified 2026-09-08).
        transcription_language_hint=True,
        # The hint does not stop gpt-4o-transcribe writing words over noise
        # and over the characters' own voices on a real microphone
        # (s_1790781273_b8b7cc: "Democrat", "Tuurlijk.", "Sexuality"; see
        # server/speech_check.py).
        participant_speech_check=True,
        # `include: ["item.input_audio_transcription.logprobs"]` probed live
        # 2026-10-12 on gpt-realtime-2.1 with gpt-4o-transcribe: acked in
        # session.updated, and every completed transcript then carried
        # `logprobs` (voice/transcript_gates.py has the measurement).
        transcription_logprobs=True,
        # The scenario bank names Gemini voices and a bank entry is not a typo.
        # Each maps to the nearest voice on this roster, stable per character,
        # so a character cast as Kore is `shimmer` on every gpt run rather than
        # a session that opens with a rejected voice and plays the gateway's
        # stock assistant instead of the character.
        voice_aliases={
            "puck": "alloy", "charon": "echo", "kore": "shimmer",
            "fenrir": "ash", "aoede": "coral", "leda": "sage",
            "orus": "verse", "zephyr": "marin",
        },
    ),
    "cascade": RealtimeCapabilities(
        family="cascade",
        relay_participant_as_text=True,
        # Argon hears, Argon thinks, ElevenLabs speaks (server/voice/cascade.py).
        # The roster is ElevenLabs default voice names; a scenario's Gemini
        # names alias onto it below. ELEVENLABS_VOICE_IDS adds cast voices.
        voices=_CASCADE_VOICES,
        # The cascade's own STT step always writes the participant transcript.
        needs_input_transcription=False,
        input_transcription_model="",
        # The runner's VAD is the only end-of-turn; nothing server-side decides.
        needs_turn_detection_null=True,
        # A session.update is simply stored and acked, and the next reply is
        # built from it, so a director's direction lands on the very next turn.
        honours_session_update=True,
        end_of_turn=None,
        end_of_turn_silence_ms=0,
        # The browser's 16 kHz goes straight to the STT step (WAV header).
        input_rate=CLIENT_RATE,
        # Nothing is ever auto-fired: a reply exists only for a response.create.
        autofire_wait=0.0,
        accepts_text_items=True,
        relay_colleagues_as_text=True,
        grant_via_text_prompt=True,
        member_tools=True,
        tool_output="request",
        autofire_at_created=False,
        transcription_language_hint=False,
        # The cascade's STT already is the second hearing a check would make.
        participant_speech_check=False,
        voice_aliases={
            "puck": "will", "charon": "brian", "kore": "sarah",
            "fenrir": "chris", "aoede": "jessica", "leda": "matilda",
            "orus": "eric", "zephyr": "bella",
        },
        # Its own casting column: every character in scenarios/v3 names a
        # `cascade:` voice (library clones chosen by ear, 2026-10-15). The
        # aliases above stay for an unqualified Gemini name (the scribe).
        casting_family="",
    ),
}


def end_of_turn_for(model: str) -> Optional[dict]:
    """The connect-time turn_detection dict `model`'s family was measured to
    honour, or None. A copy, so a caller cannot edit the row through it."""
    caps = capabilities_for(model)
    if caps is None or not caps.end_of_turn:
        return None
    return dict(caps.end_of_turn)


def end_of_turn_silence_ms_for(model: str) -> int:
    """How long the runner's own end-of-turn silence must be on `model`'s
    family (0: the runner's VAD_SILENCE_MS stands). See the gemini row."""
    caps = capabilities_for(model)
    return int(caps.end_of_turn_silence_ms) if caps is not None else 0


_CUT_SENTENCE_END = re.compile(r"[.!?][\"')\]\u201d\u2019]*(?=\s)")
_CUT_CLAUSE_END = re.compile(r"[,;:\u2014\u2013](?=\s)")


def close_cut_line(text: str) -> str:
    """The heard words of a line that was cut off, ended at their last clause,
    for the speaker's own history (RealtimeVoiceSession._kept_words).

    The sentences heard whole, when there are any: the unfinished one after
    them goes. Otherwise the words up to the last comma (or ; : dash), closed
    with a full stop, when that leaves three words or more. Otherwise every
    word, closed with a full stop: nothing shorter would still be something
    they said, and a line left open is one the model goes on with."""
    text = (text or "").strip()
    if not text:
        return text
    ends = [m.end() for m in _CUT_SENTENCE_END.finditer(text)]
    if ends:
        return text[:ends[-1]].strip()
    clauses = [m.start() for m in _CUT_CLAUSE_END.finditer(text)]
    for at in reversed(clauses):
        head = text[:at].strip()
        if len(head.split()) >= 3:
            return head + "."
    if text[-1] in ".!?":
        return text
    return text.rstrip(",;:\u2014\u2013 ") + "."


def family_of(model: str) -> str:
    """Which family a model name belongs to, or "" for one nothing covers.

    Matched on the substrings that never move in a model id rather than on an
    exact list, because the gateway carries several members of each family
    (gpt-realtime-2, -2.1, -2.1-mini; gemini-live-2.5-flash and its
    native-audio sibling) and adds more without asking us. A name that matches
    nothing returns "" and is refused loudly upstream: guessing a family is how
    a study ends up running a model whose behaviour nobody checked.
    """
    name = (model or "").lower()
    if name.startswith("cascade"):
        # REALTIME_MODEL=cascade-argon-elevenlabs: not a gateway model at all
        # but the three-step pipeline in server/voice/cascade.py.
        return "cascade"
    if "gemini" in name and "live" in name:
        # ORDER MATTERS. The native-audio sibling matches the gemini-live test
        # too, and answering "gemini-live" for it is not a near-miss: it feeds
        # that route 16 kHz input, which it accepts and then ignores forever --
        # session open, no transcription, no reply, no error. The narrower test
        # goes first.
        if "native-audio" in name:
            return "gemini-live-native-audio"
        return "gemini-live"
    if "realtime" in name and ("gpt" in name or "openai" in name):
        return "gpt-realtime"
    return ""


def capabilities_for(model: str):
    """The row for `model`, or None when the table does not cover it.

    None rather than a raise, because this is also the door other modules read
    the table through (see server/realtime_voice_session.py) and a lookup that
    explodes is a lookup callers stop making. `require_capabilities` is the
    strict form, and it is what this module's own connect() uses.
    """
    return REALTIME_FAMILIES.get(family_of(model))


def require_capabilities(model: str) -> RealtimeCapabilities:
    caps = capabilities_for(model)
    if caps is None:
        raise UnknownRealtimeModel(
            f"REALTIME_MODEL={model!r} belongs to no family in "
            f"REALTIME_FAMILIES ({', '.join(sorted(REALTIME_FAMILIES))}). "
            "Add a row for it — voices, transcription, turn detection and "
            "whether mid-session steering is honoured — before running a "
            "study on it; every one of those was different between the two "
            "families already in the table."
        )
    return caps


def casting_families() -> tuple:
    """The distinct columns a scenario's `realtime_voice` map has to carry.

    Not the same as the set of family names: two families that share a roster
    share a column (see RealtimeCapabilities.casting_family). This is what the
    bank is checked against, so adding a row that shares a roster does not
    demand a new line in every scenario file, and adding one that does NOT
    share a roster demands it immediately.
    """
    return tuple(sorted({caps.casting_key
                         for caps in REALTIME_FAMILIES.values()}))


def voices_for(model: str) -> tuple:
    """The roster `model` will accept, in casting order."""
    return require_capabilities(model).voices


def resolve_voice(model: str, voice: str = "") -> str:
    """The voice a session on `model` should open with.

    Empty means the family default. Anything else has to be on the family's
    roster: this is the check that happens BEFORE a socket exists, because on
    Gemini a wrong voice produces no error frame to check afterwards — it
    produces nothing at all, forever.
    """
    caps = require_capabilities(model)
    if not voice:
        return caps.default_voice
    if not caps.accepts_voice(voice):
        raise UnsupportedVoice(
            f"voice {voice!r} is not accepted by the {caps.family} family "
            f"(model {model!r}); it accepts {', '.join(caps.voices)}. "
            "A voice from the other family, or an ElevenLabs voice id left "
            "over from the v1 cascade, takes the whole character brief down "
            "with it and the actor then plays the gateway's stock assistant."
        )
    return voice


# -- the same table, read by the names her routes call it by ----------------
#
# input_rate_for_model / autofire_wait_for_model / accepts_text_items /
# is_openai_realtime / voice_for_model came in on origin/main as five
# independent substring tests on the model name. They are kept as names --
# server/group_room.py and server/realtime_voice_session.py import them -- but
# the answers now come out of REALTIME_FAMILIES above, so there is ONE place a
# model's behaviour is written down and one place to change it. The substring
# fallback survives only for a model the table does not cover, and is marked as
# such: a study should not be run on a model with no row (see
# require_capabilities), but a helper that raises in a hot path is a helper
# callers stop calling.


def input_rate_for_model(model: str) -> int:
    """Sample rate the bridge expects for input audio on this model.

    The native-audio Gemini route silently ignores 16 kHz input: the session
    stays open and never transcribes or replies (found 2026-09-08 after nine
    config variants failed; 24 kHz input fixed it immediately). The OpenAI
    route also reads 24 kHz, and at 16 kHz it did not go silent but heard the
    participant 1.5x fast (issue #21). The plain Gemini route takes 16 kHz.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.input_rate
    return 24000 if "native-audio" in (model or "").lower() else CLIENT_RATE


def resampler_name(inrate: int, outrate: int) -> Optional[str]:
    """Which converter `_ratecv` uses between these two rates, or None when
    the rates match and nothing converts at all.

    Named for the record, because the name is the finding: audioop.ratecv is
    a linear interpolator with no low-pass in front of it, so a 24 -> 16 kHz
    conversion folds 8-12 kHz back into the band the participant hears
    (issue #22). A later change of converter has to be visible on every
    encounter it touches, and a rate pair alone cannot say which one ran.
    """
    if int(inrate) == int(outrate):
        return None
    return "audioop.ratecv" if audioop is not None else "linear-py"


def audio_provenance(model: str) -> dict:
    """What the bridge does to the audio for `model`, for the record.

    Every value here is read from the same place the bridge reads it when it
    builds a session, so the record states what was sent rather than what a
    comment says was sent. `input_rate` is the rate of the PCM put on the wire
    (send_audio resamples the browser's CLIENT_RATE to it when they differ);
    it is also the rate the gateway was expected to read, and issue #21 is the
    finding that on the gpt row those two were not the same thing, which is
    why it has to be on the record at all.

    `input_transcription_model` is None where the family transcribes the
    participant on its own and nothing is asked for (the gemini rows). On the
    cascade it names the separate STT request, including CASCADE_STT_MODEL.
    `max_output_tokens` is None where no cap is sent. `resampler` is the
    gateway -> page downsampler; `input_resampler` the page -> gateway one,
    None when the browser's rate goes straight through.
    """
    caps = capabilities_for(model)
    rate = input_rate_for_model(model)
    return {
        "input_rate": rate,
        "input_transcription_model": input_transcription_model_for(caps) or None,
        "max_output_tokens": max_output_tokens_for(caps),
        "resampler": resampler_name(GATEWAY_OUTPUT_RATE, CLIENT_RATE),
        "input_resampler": resampler_name(CLIENT_RATE, rate),
    }


def autofire_wait_for_model(model: str) -> float:
    """How long to give the bridge to start its own reply before asking.

    Measured: the Gemini route fires about 1 s after silence, the native-audio
    route about 3.3 s. Asking too early yields a second, colliding reply.

    AUTOFIRE_WAIT still overrides everywhere, because that env knob is what the
    runner's single 1.5 s default was; the per-family value is what it falls
    back to instead of one number for every route.
    """
    env = os.getenv("AUTOFIRE_WAIT")
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    caps = capabilities_for(model)
    if caps is not None:
        return caps.autofire_wait
    return 4.5 if "native-audio" in (model or "").lower() else 1.5


def accepts_text_items(model: str) -> bool:
    """Whether conversation.item.create with text is safe on this route.

    NOTE the row comments: this is True on every family in the table now. The
    2026-08-19 finding that a text item closes the plain-Gemini socket with
    1006 was an over-specified session config, not the item; re-probed
    2026-09-10 and 2026-09-14 on a flat session config, a user-role text item
    plus response.create is accepted and answered, first delta 0.23 s. Our
    audio-recovery retry and our group scene-open both ride on that. See
    docs/migration-plan.md.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.accepts_text_items
    m = (model or "").lower()
    return "native-audio" in m or m.startswith("gpt-")


def relays_colleagues_as_text(model: str) -> bool:
    """Whether a room should TELL this member what a colleague said, in text,
    instead of fanning the colleague's audio into its input.

    True on the routes measured in production with it on: native-audio, where
    fanned-in colleague audio confused the member's turn detection, and the gpt
    fallback, where server VAD is off and fanned audio only pollutes the
    member's own committed turn. False on plain flash, which is the route our
    fan-out byte counters and give_floor's `heard_something` were measured
    against.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.relay_colleagues_as_text
    return accepts_text_items(model)


def grants_via_text_prompt(model: str) -> bool:
    """Whether handing this member the floor means injecting a text nudge and
    asking, rather than padding and committing its audio buffer.

    True on native-audio: the route has already consumed the audio with a reply
    of its own that was dropped, so a commit of padding yields an empty
    response. Injecting a text item is the only recipe that wakes a session
    which will not answer a commit -- the recipe the retired group
    scene-open was measured on.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.grant_via_text_prompt
    return "native-audio" in (model or "").lower()


def member_tools_allowed(model: str) -> bool:
    """Whether a ROOM MEMBER on this route may be given tools.

    False on native-audio: it calls end_conversation constantly and each call
    is an empty turn (measured in production, origin/main 5a45420). True
    elsewhere, which keeps END_SEGMENT_TOOL wired on the routes where it was
    measured to work. The 1:1 actor is unaffected either way -- this is a
    room-member rule.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.member_tools
    return "native-audio" not in (model or "").lower()


def tool_output_for(model: str) -> Optional[str]:
    """How a held end_conversation call is answered on this route: "request"
    or None (see RealtimeCapabilities.tool_output). An unknown model is
    answered the way it always was, not at all."""
    caps = capabilities_for(model)
    return caps.tool_output if caps is not None else None


def autofire_visible_at_created(model: str) -> bool:
    """Whether `response.created` alone is proof the bridge started a reply.

    On the gpt route the first audio delta can trail response.created by
    several seconds, and a commit + response.create sent in that gap is
    rejected as an active-response conflict; there, created is the signal. On
    plain flash our own measurement is the other way round -- the reply that
    counts is the one that produces output -- and a created that never becomes
    a delta would otherwise latch autofire_active and mute the encounter.
    """
    caps = capabilities_for(model)
    if caps is not None:
        return caps.autofire_at_created
    name = (model or "").lower()
    return not ("gemini" in name and "native-audio" not in name)


def is_openai_realtime(model: str) -> bool:
    caps = capabilities_for(model)
    if caps is not None:
        return caps.family == "gpt-realtime"
    return (model or "").lower().startswith("gpt-")


def transcription_language() -> str:
    """The language hint put on every realtime session.

    TRANSCRIPTION_LANG, default "en"; set it blank to send no hint at all.
    This is not cosmetic: without it the transcriber returned a Russian word
    and Japanese syllables from an English-speaking participant, and the
    participant's transcript is the measurement. Verified 2026-09-08 not to
    mute either Gemini route.
    """
    return os.getenv("TRANSCRIPTION_LANG", "en")


def input_transcription_model_for(caps: Optional[RealtimeCapabilities]) -> str:
    """The transcriber this family uses, or "" where none is asked for.

    INPUT_TRANSCRIPTION_MODEL overrides the row, and only on a family whose row
    says the key is needed (the gpt route): the Gemini rows transcribe on their
    own, and sending a key they were never measured with is a risk taken on the
    family whose failure mode is a silent mute. Read per call, not at import,
    so _session_payload and audio_provenance cannot disagree about it. The
    cascade makes its own STT request under CASCADE_STT_MODEL; this names it
    for provenance without adding a realtime-session transcription field.
    """
    if caps is not None and caps.family == "cascade":
        return cascade_stt_model()
    if caps is None or not caps.needs_input_transcription:
        return ""
    return setting("INPUT_TRANSCRIPTION_MODEL", "") or caps.input_transcription_model


def transcription_logprobs_for(caps: Optional[RealtimeCapabilities]) -> bool:
    """Whether this family's sessions ask for the transcriber's logprobs:
    the row says so, TRANSCRIPTION_LOGPROBS is on, and the transcriber is the
    one it was probed with (gpt-4o-transcribe; whisper-1, which
    INPUT_TRANSCRIPTION_MODEL can restore, was not)."""
    return bool(caps and caps.transcription_logprobs
                and _gates.logprobs_enabled()
                and input_transcription_model_for(caps).startswith("gpt-4o"))


def max_output_tokens_for(caps: Optional[RealtimeCapabilities]) -> Optional[int]:
    """The reply cap this family's sessions send, or None for no cap.

    REALTIME_MAX_OUTPUT_TOKENS overrides the row's value: a positive integer
    replaces it, and blank or 0 sends no cap at all (the gateway then reports
    "inf"). Unset, negative or not a number, the row stands; a typo must not
    quietly uncap a live study. Applied only where the row carries a cap,
    because only the gpt route was measured to accept the key (the older
    max_response_output_tokens is rejected there as unknown).
    """
    if caps is None or not caps.max_output_tokens:
        return None
    raw = setting_if_set("REALTIME_MAX_OUTPUT_TOKENS")
    if raw is None:
        return caps.max_output_tokens
    if raw in ("", "0"):
        return None
    try:
        value = int(raw)
    except ValueError:
        return caps.max_output_tokens
    return value if value > 0 else caps.max_output_tokens


# ── participant-turn integrity (issues #21, #24; pipeline 2026-09-23c) ──────
#
# The knobs below are researcher decisions, not measurements, so each one can
# be put back without a code change and each one is written to provenance
# (turn_gate_provenance) on every record. All read per call.

def _int_setting(name: str, default: int) -> int:
    try:
        return int(setting(name, str(default)))
    except ValueError:
        return default


def _float_setting(name: str, default: float) -> float:
    try:
        return float(setting(name, str(default)))
    except ValueError:
        return default


def min_voiced_ms() -> int:
    """PARTICIPANT_MIN_VOICED_MS, default 600. A participant turn whose commit
    held less voiced audio than this (see RealtimeVoiceSession.voiced_bar) is
    still recorded and captioned, but tagged `low_confidence` and kept out of
    the steering review and, unless it names a cast member, out of the
    director's input. 0 tags nothing."""
    return max(0, _int_setting("PARTICIPANT_MIN_VOICED_MS", 600))


def drop_voiced_ms() -> int:
    """PARTICIPANT_DROP_VOICED_MS, default 80. At or under this much voiced
    audio AND with a transcript of nothing but punctuation or fillers ("." /
    "Um..." / "Mhm."), the transcript is not a participant turn at all: it is
    written as user_turn_suppressed with its text and never recorded as said.
    -1 turns the drop off (0 still drops a commit with no voiced frame)."""
    return _int_setting("PARTICIPANT_DROP_VOICED_MS", 80)


def input_preroll_ms() -> int:
    """INPUT_PREROLL_MS, default 600: how much of the participant's audio from
    just before `speech_started` is re-sent after the gateway buffer is cleared
    (see restart_input). The runner's VAD needs min_speech_ms of voice before
    it says speech_started, so the onset is always behind the mark."""
    return max(0, _int_setting("INPUT_PREROLL_MS", 600))


def input_restart_enabled() -> bool:
    """INPUT_BUFFER_RESTART, default on. Off ("0") puts back the old behaviour,
    where everything the microphone sent since the last commit, 44 s of room
    tone at worst, went into the next participant turn's transcript."""
    return setting("INPUT_BUFFER_RESTART", "1").strip().lower() not in (
        "0", "false", "no", "off", "")


def dedupe_overlap() -> float:
    """PARTICIPANT_DEDUPE_OVERLAP, default 0.9: the share of the shorter line's
    words the longer one must contain for two transcripts inside 5 s to be one
    utterance. Was 0.6, which dropped "I have a feeling that we're not on the
    same page right now." as a copy of "Okay, I think we have..." (3 of 5
    words, and "we're" split into "we re")."""
    return _float_setting("PARTICIPANT_DEDUPE_OVERLAP", 0.9)


def merge_queued_turns() -> bool:
    """ROOM_MERGE_QUEUED_TURNS, default on: participant utterances that arrive
    while a room's floor is held are routed together, as one text, when the
    floor comes free. Every utterance is still its own user_turn. Off routes on
    the latest one alone."""
    return setting("ROOM_MERGE_QUEUED_TURNS", "1").strip().lower() not in (
        "0", "false", "no", "off", "")


def low_confidence_director() -> str:
    """PARTICIPANT_LOW_CONFIDENCE_DIRECTOR, default "named": a low_confidence
    turn (PARTICIPANT_MIN_VOICED_MS) reaches the room director only when it
    names a cast member, as fix plan #21 (a) 4 set it. "all" gives the
    director every low_confidence turn, so a real short answer ("No." is
    about 350 ms of voice) is routed on; the steering review still skips
    them. Any other value is "named"."""
    v = setting("PARTICIPANT_LOW_CONFIDENCE_DIRECTOR", "named").strip().lower()
    return "all" if v == "all" else "named"


# ── voice and rate gates (issues #21, #24; pipeline 2026-09-24a) ─────────────
#
# Calibrated on the tester's S3A session s_1790217895_4025d8 (production,
# 2026-09-23), replaying user_audio.wav through this module's SilenceDetector
# at its effective bar (500 throughout) and counting voiced frames the way
# send_audio does. Voiced ms per transcribed line, measured since the last
# commit (and, in brackets, as the branch counts it after restart_input's
# 600 ms pre-roll):
#
#   phantom  "I'm not a cat. I'm a cat. I'm a cat. ..."      340 [340] ms
#   phantom  "Goodbye. Will Lego play more games in the..."  400 [300] ms
#   real     "Does that sound good?"                          660 [660] ms
#   real     "Thank you."                                     680 [380] ms
#   real     "Two."                                           720 [720] ms
#   real     "Great, how about TC?"                          1080 [980] ms
#   real     every other line                              1.3-14 s
#
# So no voice floor separates the phantoms from the real short lines (they
# overlap at 300-400 ms), and the two gates do different jobs: the commit
# floor throws away what is too little voice to be a turn at all (a cough, a
# click, a chair), and the rate gate catches a transcript with far more words
# than its voice could carry. Real lines ran 1.4-6.1 words per voiced second
# (fastest: "Does that sound good?", 4 words over 660 ms); the phantoms 47
# and 63 (16 words over 340 ms, 19 over 300).
#
# The rate is taken over the voiced SPAN, not the voiced count (P6 review,
# pipeline 2026-09-24b). The count is how long the voice stayed above a fixed
# bar, so it shrinks fast when a speaker is a little quieter while their words
# stay the same: the same WAV replayed 2.5 dB quieter counts "Does that sound
# good?" as 460 ms (8.7 w/s), 7 dB quieter "Right. Sounds good. Casey, are
# you there?" as 360 ms (19.4), 11 dB quieter a 22-word line as 640 ms (34).
# From the first voiced frame to the last, the same lines stay put: from +6
# to -6 dB every real line under the ceiling ran at most 6.2 words per second
# of span, and the phantoms, whose voice is one short burst (span = count),
# 44-56 at every level. Further down the VAD starts splitting lines into
# several commits; giving each fragment its share of the words, the worst
# real fragment ran 15.9 (-7 dB, all 7 words of "Right. Sounds good. ..."
# on a 440 ms capture, so an overestimate), 6.0 (-8 to -10 dB) and 10.8
# (-11 dB), all kept, and at -12 dB, where the VAD has already lost 6 of 21
# turns, one fragment is dropped (17.5). Over the count at the same levels
# a bar of 20 drops 7 real lines from -11 dB and a bar of 8 drops lines from
# -2.5 dB. Scratchpad p6/review_fixes/gate_sweep.py (and *_span16.txt,
# *_count_only.txt for the numbers).

def commit_min_voiced_ms() -> int:
    """PARTICIPANT_COMMIT_MIN_VOICED_MS, default 300. A participant turn the
    runner's VAD ends with less voiced audio than this since the last commit
    is not committed at all: the gateway's buffer is cleared, the turn is
    written as participant_turn_discarded (reason "too_little_voice") and no
    reply is started. Strictly below: at the default every line of the
    calibration session is committed, the 300 ms phantom included (the rate
    gate is what stops that one). The VAD itself opens a turn only on
    min_speech_ms (250) of net voice, so this floor catches the ones that
    barely made it. 0 commits every turn, as before."""
    return max(0, _int_setting("PARTICIPANT_COMMIT_MIN_VOICED_MS", 300))


def max_words_per_voiced_s() -> float:
    """PARTICIPANT_MAX_WORDS_PER_VOICED_S, default 16 (was 8 in 24a). A
    transcript with more words per second of voiced span than this (first
    voiced frame to last; the voiced count where the span is not known), over
    a commit with less than PARTICIPANT_RATE_GATE_MAX_VOICED_MS of voice, is
    the transcriber inventing (see the calibration above): written as
    user_turn_suppressed with reason "implausible_rate" and its text, never a
    user_turn. 16 is the geometric middle of the real lines' worst (6.2) and
    the phantoms' best (44): about 2.6x of room on each side. 0 turns it
    off."""
    return max(0.0, _float_setting("PARTICIPANT_MAX_WORDS_PER_VOICED_S", 16.0))


def rate_gate_max_voiced_ms() -> int:
    """PARTICIPANT_RATE_GATE_MAX_VOICED_MS, default 1500. The rate gate looks
    only at commits with less voice than this. Over a long turn the voiced
    count is dominated by real speech and a high ratio means a fast talker
    (or unvoiced consonants under the bar), not an invention."""
    return max(0, _int_setting("PARTICIPANT_RATE_GATE_MAX_VOICED_MS", 1500))


def rate_over() -> str:
    """PARTICIPANT_RATE_OVER, default "voiced_span": what the rate gate
    divides a transcript's words by. "voiced_count" is 24a's measure (the
    voiced ms alone), for comparison with a record made under it; any other
    value is the default."""
    v = setting("PARTICIPANT_RATE_OVER", "voiced_span").strip().lower()
    return "voiced_count" if v == "voiced_count" else "voiced_span"


_RATE_WORDS = re.compile(r"[a-z0-9']+")


def transcript_words(text: str) -> int:
    """Words as the rate gate counts them: runs of letters, digits and
    apostrophes, so "I'm" is one word and punctuation is none."""
    return len(_RATE_WORDS.findall((text or "").lower().replace("’", "'")))


def implausible_rate(text: str, voiced_ms: Optional[int],
                     voiced_span_ms: Optional[int] = None) -> Optional[dict]:
    """The rate gate's verdict on one transcript: None to keep it, else the
    numbers that condemned it ({words, voiced_ms, voiced_span_ms,
    words_per_voiced_s}; the rate is None for words over no voice at all).
    The rate is over `voiced_span_ms` (see the calibration above), or over
    `voiced_ms` where the span is not known or PARTICIPANT_RATE_OVER says
    "voiced_count"; the ceiling is on `voiced_ms`, so only commits with
    little voice in them are looked at. Never applies where the voice could
    not be counted (voiced_ms None)."""
    bar = max_words_per_voiced_s()
    if voiced_ms is None or bar <= 0 or voiced_ms >= rate_gate_max_voiced_ms():
        return None
    words = transcript_words(text)
    if not words:
        return None
    # The span can never be shorter than the voice inside it.
    over = (voiced_ms if voiced_span_ms is None or rate_over() == "voiced_count"
            else max(voiced_ms, voiced_span_ms))
    rate = words / (over / 1000.0) if over > 0 else None
    if rate is not None and rate <= bar:
        return None
    return {"words": words, "voiced_ms": voiced_ms,
            "voiced_span_ms": voiced_span_ms,
            "words_per_voiced_s": round(rate, 1) if rate is not None else None}


def room_has_second_transcriber(model: str) -> bool:
    """True when a room on `model` hears the participant through more than
    the scribe: its members are told colleagues' lines in text, so each
    member's input holds only the participant, AND the runner forwards the
    members' transcripts, which it does not on the gpt route (members there
    are transcribed only at a floor grant's commit, merged and late). The
    room's near-duplicate filter runs only where this is True; anywhere else
    two transcripts of one utterance cannot happen and the filter could only
    delete real speech."""
    caps = capabilities_for(model)
    return (bool(model) and not (caps and caps.relay_participant_as_text)
            and relays_colleagues_as_text(model) and not is_openai_realtime(model))


def speech_check_family(model: str) -> bool:
    """True when `model`'s family row has suspect participant lines heard
    again before they are written (the gpt row; see the column). The
    operator's SPEECH_CHECK knob is read by the runner, on top of this."""
    caps = capabilities_for(model)
    return bool(caps and caps.participant_speech_check)


def turn_gate_provenance(model: Optional[str] = None, *,
                         room_text_relay: Optional[bool] = None) -> dict:
    """The knob values above, as this process will apply them. With `model`,
    also whether a room on it runs the near-duplicate filter at all."""
    out = {
        "participant_min_voiced_ms": min_voiced_ms(),
        "participant_drop_voiced_ms": drop_voiced_ms(),
        "input_preroll_ms": input_preroll_ms(),
        "input_buffer_restart": input_restart_enabled(),
        "participant_dedupe_overlap": dedupe_overlap(),
        "room_merge_queued_turns": merge_queued_turns(),
        "participant_low_confidence_director": low_confidence_director(),
        # Pipeline 2026-09-24a: the pre-commit voice floor and the rate gate.
        "participant_commit_min_voiced_ms": commit_min_voiced_ms(),
        "participant_max_words_per_voiced_s": max_words_per_voiced_s(),
        "participant_rate_gate_max_voiced_ms": rate_gate_max_voiced_ms(),
        # 2026-09-24b: what the rate is taken over (was the voiced count).
        "participant_rate_over": rate_over(),
        # 2026-09-28a: a transcript of sound tags alone is no_speech.
        "participant_drop_annotations": drop_annotations(),
    }
    if model:
        out["room_dedupe_second_source"] = room_has_second_transcriber(model)
        caps = capabilities_for(model)
        if caps and caps.relay_participant_as_text:
            relay = (os.getenv("CASCADE_ROOM_TEXT_RELAY", "1") != "0"
                     if room_text_relay is None else room_text_relay)
            out["room_participant_text_relay"] = relay
            out["room_dedupe_second_source"] = not relay
    if model and speech_check_family(model):
        # Pipeline 2026-09-30a, gpt only: which lines are heard again, on
        # what, within how long. Absent on every other route.
        from ..speech_check import provenance as _speech_check_provenance
        out["participant_speech_check"] = _speech_check_provenance()
    # Pipeline 2026-11-06a: the English gate runs on every route; the
    # confidence gate only where the session asks for logprobs.
    gates = _gates.provenance()
    if model and not transcription_logprobs_for(capabilities_for(model)):
        gates["transcription_logprobs"] = False
    out["participant_transcript_gates"] = gates
    return out


# ── bridge correctness (issue #23; pipeline 2026-09-23d) ─────────────────────

def cancelled_output_discard() -> bool:
    """CANCELLED_OUTPUT_DISCARD, default on, for the gpt family. A cancel was
    measured to be honoured there with a short tail (0.15-0.4 s of audio,
    diag track3 probe_cancel). Its queued audio/text is discarded before
    reply bookkeeping and recorded as cancelled_output_dropped, so the tail
    cannot open another turn. Off ("0") restores that old relay behavior.

    Cascade has its own switch, CASCADE_CANCELLED_OUTPUT_DISCARD (11-12b).
    Both policies apply to default-tail cancels from withdrawal, barge-in,
    scribe, rebrief and stale holds. Explicit discard_tail=False keeps room
    holds' queued frames. On native Gemini a cancel is inert and its output
    remains a continuation (see _resume_seam).
    """
    return setting("CANCELLED_OUTPUT_DISCARD", "1").strip().lower() not in (
        "0", "false", "no", "off", "")


def discards_cancelled_output(model: str) -> bool:
    """True when sessions on `model` drop a cancelled reply's tail; see
    cancelled_output_discard."""
    if family_of(model) == "cascade":
        return setting("CASCADE_CANCELLED_OUTPUT_DISCARD", "1").strip().lower() not in (
            "0", "false", "no", "off", "")
    return is_openai_realtime(model) and cancelled_output_discard()


def bridge_provenance(model: str) -> dict:
    """What the bridge does to the agent's side of the record for `model`.

    `cancelled_output` is "discard" or "relay" (see cancelled_output_discard).
    `agent_transcript_items` is how a reply the gateway delivers as several
    output items is recorded: "joined" since 2026-09-23d (every item's line,
    in order, one space apart); before that the last item's line replaced the
    others and there was no field."""
    return {
        "cancelled_output": ("discard" if discards_cancelled_output(model)
                             else "relay"),
        "agent_transcript_items": "joined",
    }


# ── room reply lifecycle and clocks (issues #23, #24; pipeline 2026-09-23e,
# room pacing 2026-09-23c) ───────────────────────────────────────────────────
#
# Same rules as the two sections above: each knob can be put back without a
# code change, each is read per call, and pacing_provenance writes the values
# this process applies onto every record.

def _on_setting(name: str, default: str = "1") -> bool:
    return setting(name, default).strip().lower() not in (
        "0", "false", "no", "off", "")


def room_commit_only_grant() -> bool:
    """ROOM_COMMIT_ONLY_GRANT, default on. On a family where the commit
    itself starts the reply (the gpt route, as 1:1 commit_turn already relies
    on), GroupRoom.give_floor commits and marks the reply requested instead of
    committing and sending response.create behind it. The pair started the
    reply twice over: the create was refused ("the gateway had already started
    this reply; the extra response.create was refused", on almost every gpt
    grant on 2026-09-23) or granted, which is the duplicate reply. Off puts
    the commit + response.create back."""
    return _on_setting("ROOM_COMMIT_ONLY_GRANT")


def room_grant_unanswered_s() -> float:
    """ROOM_GRANT_UNANSWERED_S, default 6.0 (3.0 until room pacing
    2026-09-24a), at most 15. How long a commit-only grant waits for the
    reply the commit should have started (response.created came 0.41-0.88 s
    after the commit in five of five probes, diag track3/review3) before
    asking with an explicit response.create, which is then the only create
    for that turn. 3 s was too short: in the P5 S4A sim a gpt reply took
    5.09 s from grant to first audio, the fallback create went out at 3.03 s
    and was refused because the commit's own reply had started by then. The
    grant holds the bridge's REQUEST_UNANSWERED_S off for its own window
    (expect_commit_reply's hold_s), so the two watchdogs cannot both ask
    again for one commit."""
    return min(max(_float_setting("ROOM_GRANT_UNANSWERED_S", 6.0), 0.0), 15.0)


def room_adopt_guard() -> bool:
    """ROOM_ADOPT_GUARD, default on. A held (suppressed) reply is not adopted
    as a turn when it holds no audio at all, or when the suppression's cancel
    was honoured (the gpt route), which leaves a fragment: S4A 2026-09-23
    recorded Priya saying "That works for", audio_ms 0, from exactly such a
    hold. The refusal is written as held_reply_refused with the held text.
    Off adopts them as before."""
    return _on_setting("ROOM_ADOPT_GUARD")


def room_split_turn_s() -> float:
    """ROOM_SPLIT_TURN_S, default 1.5. A participant who starts speaking again
    within this many seconds of their own last commit is continuing that turn,
    not interrupting the character now answering it: the barge-in no longer
    cancels that reply (split_turn_extended is written instead) and the new
    speech is committed and answered as the next turn. 0 turns it off and
    every barge-in cancels, as before. Rooms only; the 1:1 end-of-turn window
    is a separate, deferred decision (fix plan #23 (b) 8)."""
    return max(0.0, _float_setting("ROOM_SPLIT_TURN_S", 1.5))


def followup_gap_s() -> float:
    """FOLLOWUP_GAP_S, default 1.0 (the researchers' decision of 2026-09-29,
    room pacing 2026-09-29a). The silence the participant hears after a
    character's line, counted from when the page says it has finished
    playing, before the next character of the same room turn is given the
    floor (see _await_followup_gap in realtime_voice_session). It was granted
    at the previous reply's generation end, and so started 0.0-0.2 s after
    that line on the page. Below 0 puts that back."""
    return _float_setting("FOLLOWUP_GAP_S", 1.0)


def room_resume_hold_s() -> float:
    """ROOM_RESUME_HOLD_S, default 8.0 (#299). In a room, the first character
    of a turn is not granted the floor while the participant is still talking
    or their next line is still being transcribed: they paused about a second
    mid-thought, the 900 ms end of turn closed the first half, and the second
    half used to draw a second character's reply queued straight behind the
    first. Held instead, the second half joins the turn (RoomHearing.
    merge_accepted) and one character answers the whole thing. No hold at all
    when they have stopped, so an ordinary turn waits no longer than before.
    Since 2026-11-27a (#322) this bounds the wait for what is owed after they
    were last heard speaking (a closing turn, a transcript); it does not run
    while their voice is heard, which room_resume_speaking_max_s bounds. 0
    turns the hold off."""
    return max(0.0, _float_setting("ROOM_RESUME_HOLD_S", 8.0))


def room_resume_speaking_max_s() -> float:
    """ROOM_RESUME_SPEAKING_MAX_S, default 60.0 (#322). The longest a resume
    hold lasts, from its start, while the participant's voice is still heard.
    A participant who goes on talking for 12 or 29 s is not spoken over at
    ROOM_RESUME_HOLD_S any more; this is the guard for a microphone that never
    goes quiet (a fan, a television), so one stuck signal cannot silence the
    room for good. Never less than ROOM_RESUME_HOLD_S."""
    return max(0.0, _float_setting("ROOM_RESUME_SPEAKING_MAX_S", 60.0))


def room_beat_filler_defers() -> int:
    """ROOM_BEAT_FILLER_DEFER, default 3 (#297). The most consecutive
    participant turns that are only a filler or hesitation ("Um", "I think",
    "Okay, um.", "So": is_beat_filler) one planted beat may be held over in a
    cascade room. Ben's two S3A sessions spent 6 of 15 beats on such a turn,
    three of them on three fillers in a row, so a cap of 2 would still have
    fired one on "So". The character answers the filler as usual; the beat
    fires on the next turn that carries words. 0 turns the guard off."""
    return max(0, _int_setting("ROOM_BEAT_FILLER_DEFER", 3))


def room_keep_addressee() -> int:
    """ROOM_KEEP_ADDRESSEE, default 1 (#297). The most unnamed participant
    turns in a row the character who just spoke may keep, when the turn
    answers their question or follows up on what they said
    (RealtimeVoiceSessionRunner._keeps_last_speaker). Prod runs no director
    (DIRECTOR_ROUTE=0), so every unnamed turn rotated to the next character
    in cast order: in Ben's two S3A sessions 0 of 41 unnamed turns went back
    to the one who had just spoken, and on 11 he was plainly answering them.
    1, not 2: the character who asks most (S3A Alex) could otherwise hold 3
    of every 4 turns, and dominance is a measured quantity. 0 is the old
    rotation and anti-dominance exactly."""
    return max(0, _int_setting("ROOM_KEEP_ADDRESSEE", 1))


def probe_after_seconds() -> float:
    """PROBE_AFTER_SECONDS, default 12, read the way the watchdog always has
    (the process environment), so this is the value the probe fires on."""
    try:
        return float(os.getenv("PROBE_AFTER_SECONDS", "12"))
    except ValueError:
        return 12.0


def probe_tick_s() -> float:
    """PROBE_TICK_SECONDS, default 1. How often the silence watchdog looks.
    It used to sleep PROBE_AFTER_SECONDS between looks, so a probe fired 12-24
    s after its clock started rather than 12 (diag track4)."""
    return min(max(_float_setting("PROBE_TICK_SECONDS", 1.0), 0.05),
               max(probe_after_seconds(), 0.05))


def probe_idle_from_playback() -> bool:
    """PROBE_IDLE_FROM_PLAYBACK, default on. The participant's silence is
    counted from the later of their last activity and the moment the last
    reply finished PLAYING (the runner's playback cursor), not from when it
    finished generating: the gateway delivers about 2.5x faster than real
    time, so the old clock left a participant about 4 s of actual silence
    before a 12 s probe. Off counts from activity alone, as before."""
    return _on_setting("PROBE_IDLE_FROM_PLAYBACK")


def handoff_idle_s() -> float:
    """HANDOFF_IDLE_S, default 3. Once a timeboxed interaction's clock has
    run out (S1's two minutes), how long the participant has to be silent,
    on the same playback-aware clock as the probe, before the character is
    briefed with the closing line and made to say it (pipeline 2026-09-24a).
    Before, the hand-off was
    briefed only at the end of the participant's next turn and then probed
    after PROBE_AFTER_SECONDS: a silent participant waited about 50 s (P5
    S1A sim, 95-145 s). 0 hands off on the first quiet tick."""
    return max(0.0, _float_setting("HANDOFF_IDLE_S", 3.0))


# ── room memory hygiene (pipeline 2026-10-01a) ───────────────────────────────
#
# What a room character's OWN conversation (its gpt realtime session) keeps of
# lines nobody heard. Until 10-01a it kept everything it generated: the whole
# of a line the participant cut off after two seconds (generation runs about
# five times faster than playback, so the whole line, usually), every reply a
# room suppressed and then threw away, and the full text of a colleague's cut
# line as told to it. The researchers' decision of 2026-10-01 is that no
# generated-but-unheard reply silently enters a character's memory, and that
# characters get the HEARD words after a cut; the director's history keeps the
# full generated text, so routing is unchanged.
#
# The gateway facts this rests on, measured live on 2026-09-30
# (gpt-realtime-2.1 through the Cornell LiteLLM gateway, GA event names):
# conversation.item.delete is accepted, acked with conversation.item.deleted,
# and the deleted reply is no longer remembered (4/4); a reply very often has
# TWO output items (3 of 4), so every one of them is deleted; deleting all of
# them and then creating an assistant output_text item with previous_item_id
# set to the item before the reply leaves exactly the heard words, in place,
# with later items still after it (3/3); system-role input_text items are
# accepted. conversation.item.truncate (audio_end_ms) is acked but the gateway
# then drops the transcript, so the heard part could not be recalled as text
# (4/4): it is never used here.
#
# Same rules as the knobs above: each can be put back without a code change,
# each is read per call, room_memory_provenance writes what this process
# applies onto every record. Rooms on the gpt route, and since 2026-11-16b
# cascade rooms (CASCADE_ROOM_MEMORY; nudges stay user there): native-audio
# and Gemini rooms, and every 1:1 session, are untouched.

def room_cut_memory() -> str:
    """ROOM_CUT_MEMORY, default "replace". A room line the participant cut
    off is replaced in that character's own conversation by the words heard
    on the playback clock (every message item of the reply deleted after its
    response.done, function_call items kept; the heard words put back where
    the line was; only deleted when nothing was heard, as for a line queued
    behind the one cut), and a reply that was never played (a suppressed
    hold refused, stale, expired or dropped; a reply a re-brief cancelled) is
    deleted. "keep" restores 30a: the character remembers everything it
    generated. Anything else reads as the default."""
    v = (setting("ROOM_CUT_MEMORY", "replace") or "").strip().lower()
    return v if v in ("replace", "keep") else "replace"


def room_told_text() -> str:
    """ROOM_TOLD_TEXT, default "heard". What the other characters are told
    (GroupRoom.tell) about a line the participant cut off: the heard words;
    and a line they were already told in full because it was cut while still
    playing after its turn is corrected in place. "generated" restores 30a:
    they are told the whole generated line."""
    v = (setting("ROOM_TOLD_TEXT", "heard") or "").strip().lower()
    return v if v in ("heard", "generated") else "heard"


def room_nudge_role() -> str:
    """ROOM_NUDGE_ROLE, default "system". The role of the retry and
    unanswered nudges (AUDIO_RETRY_NUDGE, UNANSWERED_NUDGE) a ROOM member is
    given: as user items they were lines the participant never said, sitting
    in the character's memory as theirs. "user" restores 30a. 1:1 sessions
    are always "user" whatever this says (RealtimeVoiceSession.nudge_role),
    and so are rooms off the gpt route (room_memory_nudge_role)."""
    v = (setting("ROOM_NUDGE_ROLE", "system") or "").strip().lower()
    return v if v in ("system", "user") else "system"


def cascade_room_memory() -> bool:
    """CASCADE_ROOM_MEMORY, default on (pipeline 2026-11-16b, #297). Whether
    cascade rooms run the 10-01a rules too. Until 11-16b they never did: a
    cascade character kept the whole of a line the participant cut off, and
    of a line queued behind it that never played at all, and its colleagues
    were told both in full (Ben's S3A cascade session: Alex's queued line was
    never heard, Alex then said "I already answered that", and Ben replied
    "No, you didn't"). The cascade's conversation is local (CascadeSocket
    .items), so a delete or an insert is applied and acked at once; the
    heard words come from the runner's playback clock, as on gpt. Its
    nudges stay user items (room_nudge_role is gpt only: a mid-conversation
    system message was measured on gpt alone, and LiteLLM may move Gemini's
    into system_instruction). "0", "off", "false" or "no" restores the
    cascade room of 11-16a exactly. Read when a member is configured
    (GroupRoom._configure_memory), which keeps it on that session for the
    member's life: set it before the encounter starts."""
    v = (setting("CASCADE_ROOM_MEMORY", "on") or "").strip().lower()
    return v not in ("0", "off", "false", "no")


def room_memory_active(model: str) -> bool:
    """Whether the knobs above apply to a ROOM on `model`: the gpt route,
    where item deletes were measured, and the cascade route while
    CASCADE_ROOM_MEMORY is on (its conversation is ours). Never native-audio
    or Gemini, and never a 1:1 session, whatever this says; `active` on the
    record means "a room on this model"."""
    model = model or ""
    return is_openai_realtime(model) or (
        family_of(model) == "cascade" and cascade_room_memory())


def room_memory_nudge_role(model: str) -> str:
    """The role a room member's retry and unanswered nudges take on
    `model`: ROOM_NUDGE_ROLE on the gpt route, "user" everywhere else (a
    cascade member's included, see cascade_room_memory)."""
    return room_nudge_role() if is_openai_realtime(model or "") else "user"


def room_memory_effective(model: str, active: Optional[bool] = None) -> bool:
    """Whether a room on `model` runs anything other than 30a: on a route
    room_memory_active names (`active`, when the caller already knows it
    for one member), and with at least one knob away from its 30a value
    (keep, generated, user; the nudge knob counts on the gpt route only,
    since nowhere else is it applied). Only then does a room member track
    its items, and only then do the room's records carry the 10-01a fields
    (assistant_turn response_id / memory / told, nudge_role on a retry): at
    keep / generated / user a room's frames AND records are 30a's, and only
    provenance `room_memory` says which rules ran."""
    model = model or ""
    if not (room_memory_active(model) if active is None else active):
        return False
    if is_openai_realtime(model):
        return (room_cut_memory(), room_told_text(), room_nudge_role()
                ) != ("keep", "generated", "user")
    return (room_cut_memory(), room_told_text()) != ("keep", "generated")


def room_memory_provenance(model: str, room: Optional[bool] = None) -> dict:
    """The room memory rules as this process applies them (pipeline
    2026-10-01a). `active` is whether they apply to a room on `model` (False
    off the gpt route; 1:1 is never touched); `effective` is whether the
    encounter runs anything other than 30a, which is the flag to select
    encounters by: a room on the gpt route with a knob away from 30a
    (room_memory_effective), and never an encounter without a room (`room`
    False, which the runner passes for every 1:1 encounter: nothing of
    10-01a runs there, and until 2026-10-01's review every 1:1 gpt
    encounter said True). With `room` unsaid (the /health report, which
    has no encounter) it is what a room on `model` would run.
    `heard_basis` is not a knob: a floor
    holder's heard words are its line's words that fit in the playback
    clock's heard milliseconds (the instant its playback_cut reads) at the
    character's speaking rate; a line cut while still playing after its turn,
    or queued behind the line cut, keeps playback_cut's share of its words
    (none, for a queued one). `settle_s` / `op_ttl_s` are
    REALTIME_MEMORY_SETTLE_S and REALTIME_MEMORY_OP_TTL_S, read at import."""
    return {
        "cut_memory": room_cut_memory(),
        "told_text": room_told_text(),
        # The role that applies on `model`: a cascade room's nudges are
        # user items whatever ROOM_NUDGE_ROLE says (11-16b, #297).
        "nudge_role": ("user" if family_of(model or "") == "cascade"
                       else room_nudge_role()),
        "active": room_memory_active(model),
        "cascade": cascade_room_memory(),
        "effective": room is not False and room_memory_effective(model),
        "heard_basis": {"cut_floor_holder": "play_clock_wpm",
                        "cut_still_playing": "play_clock_share",
                        "cut_queued": "play_clock_share"},
        "settle_s": MEMORY_SETTLE_S,
        "op_ttl_s": MEMORY_OP_TTL_S,
    }


_ITEM_SEQ = itertools.count(1)


def new_item_id(kind: str) -> str:
    """A conversation item id of ours: `rf_<kind>_<8 hex>_<seq>`, at most 32
    characters of [a-z0-9_], the shape the realtime API documents for client
    ids. Unique in this process, which is all a conversation needs. A told
    note is never SENT under one (GroupRoom.tell's frame is 28b's, with no
    id): it is only the bridge's name for that note until the gateway's
    conversation.item.added gives its own (see _match_pending_create). A
    re-inserted heard line is sent under one, falling back to the measured
    id-less frame if the gateway refuses it. Measured 2026-10-01: the
    gateway takes a client item id and echoes it in conversation.item.added."""
    k = "".join(c for c in (kind or "x").lower() if c.isalnum())[:2] or "x"
    return f"rf_{k}_{os.urandom(4).hex()}_{next(_ITEM_SEQ):x}"[:32]


# ── room members the gateway closed (pipeline 2026-10-14a) ──────────────────
#
# A 1:1 session the gateway closes is rebuilt inside the encounter
# (RECONNECT_LIMIT; the runner's _reconnect_after_gateway_close). A room
# member's was not: it left the room for good, and when the gateway restarted
# (WebSocket 1012, "service restart") it closed every member at once and the
# room answered nobody for the rest of the encounter (S4A sim on 01f10f0,
# 2026-10-14: all three members at 154.7 s, then 39 participant turns written
# as group_turn_no_members). A member is now rebuilt as the same character,
# with the same voice and brief, and seeded with the room's conversation as
# that character was left holding it (the runner's _rebuild_member).

def room_reconnect_limit() -> int:
    """ROOM_RECONNECT_LIMIT, default 2: how many times one encounter may
    rebuild each room member whose session the gateway closed. Every connect
    attempt counts, so a member the gateway keeps refusing stops costing a
    session at the limit. Per member, not per room: one gateway restart
    closes every member at once. 0 turns it off: a member the gateway
    closed is handled as on 10-01a (it stays in the room until a send to it
    fails, then leaves it). A value that is not a whole number reads as the
    default."""
    raw = (setting("ROOM_RECONNECT_LIMIT", "2") or "").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 2


def reconnect_provenance(model: str) -> dict:
    """What happens to a session the gateway closes, as this process applies
    it (pipeline 2026-10-14a). `one_to_one_limit` is REALTIME_RECONNECT_LIMIT
    (rebuilds per encounter, read at import), `room_member_limit`
    ROOM_RECONNECT_LIMIT (per member per encounter). `room_seed` is how a
    rebuilt member on `model` is given the conversation so far: as items in
    its new conversation on the gpt route ("conversation_items": the
    participant's lines, its own lines and its colleagues' told notes, as
    room memory left them), elsewhere as a recap in its brief for one reply
    ("brief_recap"), the way a rebuilt 1:1 session is."""
    return {
        "one_to_one_limit": RECONNECT_LIMIT,
        "room_member_limit": room_reconnect_limit(),
        "room_seed": ("conversation_items" if is_openai_realtime(model or "")
                      else "brief_recap"),
    }


def pacing_provenance() -> dict:
    """The knob values above, as this process will apply them.
    `room_play_clock` is not a knob: "per_turn" since 2026-09-23e, when the
    room's heard_seconds / playback_cut stopped accumulating across turns."""
    return {
        "room_grant": ("commit_only" if room_commit_only_grant()
                       else "commit_and_create"),
        "room_grant_unanswered_s": room_grant_unanswered_s(),
        "room_adopt_guard": room_adopt_guard(),
        "room_split_turn_s": room_split_turn_s(),
        "followup_gap_s": followup_gap_s(),
        "room_resume_hold_s": room_resume_hold_s(),
        "room_resume_speaking_max_s": room_resume_speaking_max_s(),
        "room_beat_filler_defer": room_beat_filler_defers(),
        "room_keep_addressee": room_keep_addressee(),
        "room_play_clock": "per_turn",
        "probe_after_s": probe_after_seconds(),
        "probe_tick_s": probe_tick_s(),
        "probe_idle_from": ("playback" if probe_idle_from_playback()
                            else "activity"),
        "handoff_idle_s": handoff_idle_s(),
    }


def deferral_blank_audible() -> bool:
    """DEFERRAL_BLANK_AUDIBLE, default off. A reply the runner reads as a
    deferral ("I'll wait for Casey to answer.") is blanked from the record
    only when none of its audio was relayed; one the participant heard keeps
    its text and is flagged `deferral` (fix plan #23 (b) 7). On blanks every
    deferral, as before 2026-09-23f. The text is in deferral_output either
    way."""
    return _on_setting("DEFERRAL_BLANK_AUDIBLE", "0")


def heard_text_wpm() -> float:
    """HEARD_TEXT_WPM, default turn_audio.WPM (170). The speaking rate that
    turns a cut turn's relayed audio into a word count for `heard_text`
    until the character has enough clean turns of its own to measure one
    (HEARD_TEXT_CALIBRATE)."""
    return min(max(_float_setting("HEARD_TEXT_WPM", _WPM), 60.0), 400.0)


def heard_text_calibrate() -> bool:
    """HEARD_TEXT_CALIBRATE, default on. `heard_text` uses the character's
    own rate in this encounter (words over relayed audio on its whole,
    uncut turns) once there is enough of it; off uses HEARD_TEXT_WPM
    throughout."""
    return _on_setting("HEARD_TEXT_CALIBRATE")


def record_provenance() -> dict:
    """What the runner does to an agent line before it is recorded
    (pipeline 2026-09-23f). `deferral_names` is not a knob: the regex's name
    slots are case-sensitive since 2026-09-23f."""
    return {
        "deferral_blank": ("always" if deferral_blank_audible()
                           else "no_audio_only"),
        "deferral_names": "case_sensitive",
        "heard_text": {
            "turns": "interrupted_or_cap_truncated",
            "basis": "relayed_audio",
            "wpm": heard_text_wpm(),
            "calibrate": heard_text_calibrate(),
        },
    }


# Transcriber output that is not a word of anybody's: fillers and hesitation
# sounds only. Deliberately NOT a list of stock phrases ("thank you", "bye"):
# those are also things participants say, and the transcriber's inventions of
# them are handled by the voiced-audio count, not by their wording.
_FILLERS = frozenset((
    "um", "umm", "uh", "uhh", "uhm", "er", "erm", "ah", "eh", "hm", "hmm",
    "hmmm", "mm", "mmm", "mhm",
))


def drop_wordless() -> bool:
    """PARTICIPANT_DROP_WORDLESS, default on. A transcript with no letter or
    digit in it at all ("." / "..." / "```" / "。") is the transcriber
    describing a sound, not a participant saying something, at ANY voiced
    level: written as user_turn_suppressed{no_speech} with its text and never
    answered. Measured 2026-09-24 on the P6 verification runs: three such
    lines over 300-500 ms of voice (playback bleed and a breath) were kept as
    low_confidence turns and a character replied to each. Fillers with letters
    ("Hmm.", "Okay") are unaffected. 0 turns this off."""
    return _int_setting("PARTICIPANT_DROP_WORDLESS", 1) != 0


def is_wordless(text: str) -> bool:
    """True for a non-empty transcript with no letter or digit in it."""
    return bool((text or "").strip()) and re.search(r"[^\W_]", text or "") is None


def is_filler_only(text: str) -> bool:
    """True for a transcript with no word in it that is not a filler: "" /
    "." / "..." / "Um..." / "Mhm." / "Hmm, uh."."""
    words = re.findall(r"[^\W_]+", (text or "").lower())
    return all(w in _FILLERS for w in words)


# #297: what a participant says while they are still finding their words, on
# top of _FILLERS. Lexical only: voiced_ms does not separate the cases ("Um"
# 600 ms, "clear desk" 600 ms, "Okay, we will." 700 ms in Ben's S3A sessions).
# Greetings and answer words ("hi", "hello", "yes", "no", "fine", "sure",
# "good") are deliberately absent, so t0_hello still fires on "Hi." and a real
# decision still gets the beat.
_BEAT_MARKERS = frozenset((
    "so", "well", "okay", "ok", "yeah", "yep", "yup", "right", "alright",
    "like", "and", "but", "or", "what", "huh", "wait", "sorry", "oh", "then",
    "just", "now", "actually",
))
_BEAT_PHRASES = ("i think", "i mean", "you know", "all right", "i guess",
                 "let me see", "let me think")


def is_beat_filler(text: str) -> bool:
    """True for a short participant turn that holds no answer yet: "Um",
    "I think", "Uh, what", "Okay, um.", "So", "Wait, what?" (#297). At most
    four words, every one a filler or marker once the hesitation phrases are
    taken out. A phrase followed by "so" is an answer and stays ("I think
    so", "I guess so"). Empty text is False: a missing or suppressed
    transcript has its own clarification and suppression paths."""
    words = re.findall(r"[^\W_]+", (text or "").lower())
    if not words or len(words) > 4:
        return False
    rest = " ".join(words)
    for phrase in _BEAT_PHRASES:
        rest = re.sub(r"\b%s\b(?! so\b)" % phrase, " ", rest)
    return all(w in _FILLERS or w in _BEAT_MARKERS for w in rest.split())


def drop_annotations() -> bool:
    """PARTICIPANT_DROP_ANNOTATIONS, default on (pipeline 2026-09-28a). A
    transcript made only of the transcriber's own sound tags ("(laughter)",
    "[background noise]", "[Music]", "(inaudible)", several of them, with any
    punctuation around them) is suppressed as no_speech, the word-less rule's
    path, at any voiced level. gpt-4o-transcribe writes these over bleed,
    breath and room noise; on 2026-09-24c "(laughter)" over 1000 ms of voice
    was a steering pair's participant line and "[background noise]" over
    2600 ms was routed to a character (S4A s_1790278989_77ee7e). Letters
    inside the brackets are the tag's, not the participant's, so the
    word-less rule could not see them. A word outside the tags keeps the
    whole line ("Yeah (laughs)"). 0 turns this off."""
    return _int_setting("PARTICIPANT_DROP_ANNOTATIONS", 1) != 0


# One tag, innermost first so "((coughs))" comes apart in two passes. Square
# and round brackets only: they are what gpt-4o-transcribe and whisper write.
_ANNOTATION_TAG = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")


def is_annotation_only(text: str) -> bool:
    """True for a transcript that holds at least one [..] or (..) tag and no
    letter or digit outside them."""
    rest = text or ""
    if not _ANNOTATION_TAG.search(rest):
        return False
    while True:
        stripped = _ANNOTATION_TAG.sub(" ", rest)
        if stripped == rest:
            break
        rest = stripped
    return re.search(r"[^\W_]", rest) is None


def voice_for_model(voice: str, model: str) -> str:
    """The voice name this model family accepts, translating across families.

    The scenario bank names Gemini voices. On the gpt route those names are
    rejected, and a rejected voice takes the whole character brief down with
    it, so each is mapped to the nearest voice on that family's roster
    (`voice_aliases` on the row). Stable per character, like the Gemini
    assignment.

    This is the LENIENT door, for a voice that arrived from a scenario file.
    `resolve_voice` is the strict one: it still refuses a name that is neither
    on the roster nor a known alias, because that is a typo or a leftover
    ElevenLabs id and permanent silence is the worst way to find out.
    """
    if not voice:
        return voice
    caps = capabilities_for(model)
    if caps is None:
        return voice
    if caps.accepts_voice(voice):
        return voice
    alias = caps.voice_aliases.get(voice.lower())
    if alias:
        return alias
    lowered = voice.lower()
    for known in caps.voices:
        if known.lower() == lowered:
            return known
    # No alias and not on the roster: hand it back UNTRANSLATED so that
    # connect()'s resolve_voice still refuses it by name. origin/main fell back
    # to "alloy" here, which is right for a scenario-bank voice and wrong for a
    # typo or a leftover ElevenLabs id -- those would then run the whole wave in
    # a voice nobody chose, and the record would say so without anyone noticing.
    # The bank's own names are covered by voice_aliases above; anything else is
    # a mistake worth stopping for.
    return voice


# How long a reply we asked for may produce nothing at all before events()
# declares it lost. 45 s matches the timeout the group sequencer already waits
# out (realtime_voice_session._speak_as), so a stalled reply is called dead at
# the same moment whichever loop is watching it.
RESPONSE_STALL_S = float(setting("REALTIME_RESPONSE_STALL_S", "45"))
# How often events() comes up for air to run that check. Nothing on the wire is
# normal between turns, so this is a poll interval, not a socket timeout.
RECV_POLL_S = 5.0

# A SECOND stall detector, audio-specific, beside RESPONSE_STALL_S rather than
# in place of it. The two answer different questions and are set from different
# measurements:
#
#   RESPONSE_STALL_S asks "has this reply produced ANYTHING lately?" and is
#   matched to the group sequencer's own wait so both loops give up on a dead
#   reply at the same moment. It is the right bar for a reply that never said a
#   word, and lowering it would call a slow-but-live reply dead in one loop while
#   the other was still waiting for it.
#
#   AUDIO_ABSENT_S asks the narrower question "the words of this reply have
#   arrived - where is the voice?". Measured live on nto.gemini-live-2.5-flash
#   through this gateway (190 replies), the first audio delta follows the last
#   transcript delta within 0.14 s on 90% of healthy replies and within 2.65 s
#   on every one of them; the only longer waits were replies the gateway had
#   abandoned outright, which resumed only when the participant spoke again (a
#   fresh commit) or were called dead by RESPONSE_STALL_S after 45 s of silence.
#   3 of 4 single-mode encounters had one. The bar sits at three times that
#   tail, and the clock is HELD while the participant is talking: Gemini's own
#   turn detection withholds a reply's audio while it hears speech and delivers
#   it the moment the speech stops, and a retry issued in that window would
#   commit half of the participant's sentence as a turn.
#
#   The same bar closes a THIRD shape, seen live on the first after-wave: a
#   reply's audio arrives - all of it, 10 words in 2.5 s - and then nothing,
#   ever: no response.done. Only RESPONSE_STALL_S ended it, 45 s later, and
#   every commit the participant made in between was refused by commit_turn as
#   "a reply is in flight". Measured over 502 properly-closed replies across
#   six waves, the longest a healthy reply ever goes quiet between two of its
#   own output frames, net of participant speech, is 3.9 s (p90 1.1 s), so a
#   reply that has said something and then said nothing for 8 s is over. It is
#   closed out as heard - retried only if its audio is short of its words by
#   the usual rule, and never re-spoken when it was delivered whole.
AUDIO_ABSENT_S = float(setting("REALTIME_AUDIO_ABSENT_S", "8"))
# How many times ONE participant turn's reply may be re-requested when its audio
# was demonstrably lost. One, enforced by a counter on the turn (see
# retry_response): a retry that also fails is finalised as truncated by the
# existing detection and the encounter moves on, so a gateway that is broken
# for good costs one extra request per turn and never a loop.
AUDIO_RETRY_LIMIT = 1
# What the retry puts in front of the model, as a user text item, before asking
# again. It is the ONLY thing measured to bring an abandoned Gemini reply back:
# a commit of 300 ms of silence and a commit of 1.2 s of room noise (the
# sequence the group sequencer uses to make a session speak) each produced
# nothing at all after a dead reply, and the turn fell to the 45 s watchdog;
# this item produced a complete, properly closed reply 0.23 s later. It is
# never spoken by the participant and never enters the participant transcript;
# the runner writes it on the audio_retry event so a rater can see that the
# line that follows answers a lost-audio prompt, not the participant.
AUDIO_RETRY_NUDGE = setting(
    "REALTIME_AUDIO_RETRY_NUDGE",
    "(I didn't hear that - the audio dropped. Could you say it again?)",
)
# A truncation verdict is not acted on the instant it lands. It is HELD for
# this long, and dropped if anything in that window says the gateway stopped
# the reply for a reason of its own:
#
#   * the participant is talking. Gemini's own turn detection interrupts a
#     reply ~250-300 ms after it hears speech, and it hears speech the runner's
#     VAD does not: a voice under VAD_RMS_THRESHOLD, or one that has not yet
#     been going for min_speech_ms. Both were measured to produce exactly the
#     truncation signature (bare response.done, 200-1700 ms of audio for
#     17-48 words) with `vad.speaking` still False. Re-asking then puts the
#     character back on top of the participant's sentence, which is the
#     interruption path being undone from underneath. The window is checked
#     against the VAD's HINT (any frame over VAD_HINT_RMS, no minimum
#     duration - see SilenceDetector.active_within), which fires on the first
#     frame of a soft voice rather than 250 ms into a loud one.
#   * the gateway starts a reply of its own (response.created). That is what
#     it does after interrupting itself for speech it heard, once the speech
#     stops; the truncated head was never lost, it was superseded.
#   * the participant's turn ends (a commit) or a barge-in cancels the reply.
#
# One second, because the interruption latency is a quarter of that and the
# VAD hint is real-time; a genuine truncation costs one extra second of dead
# air before the line is re-asked, against the ~1 s the participant already
# sat through hearing it stop. The absent detector needs no such window: its
# bar is eight seconds of quiet already.
AUDIO_RETRY_QUIET_S = float(setting("REALTIME_AUDIO_RETRY_QUIET_S", "1.0"))
# A reply the gateway is looping on (measured once: one sentence repeated 883
# times, 15,868 words and 224 s of audio pushed in 30 s of wall time) is "short
# of its transcript" by the arithmetic and is not a thing to ask for again.
AUDIO_RETRY_MAX_WORDS = int(setting("REALTIME_AUDIO_RETRY_MAX_WORDS", "200"))
AUDIO_RETRY_MAX_AUDIO_MS = int(setting("REALTIME_AUDIO_RETRY_MAX_AUDIO_MS", "20000"))

# How long update_instructions() waits for a session.updated before calling a
# brief undelivered. Only ever spent on a family whose row says the ack is
# coming; measured at 38-381 ms live, so this is a generous ceiling rather than
# a budget, and it is paid on the director's path, never on the participant's.
UPDATE_ACK_S = float(setting("REALTIME_UPDATE_ACK_S", "2.0"))

# Room memory hygiene (pipeline 2026-10-01a; see room_cut_memory). A reply's
# items are only touched once its response.done has been seen, so nothing of
# it can be added after the delete, and the delete/insert frames for a member
# must reach the gateway before any later frame that starts a reply there (one
# socket, frames handled in order). A reply-start to a member with an operation
# still waiting therefore waits for it, for at most MEMORY_SETTLE_S, and goes
# anyway after that (written as member_memory_late): a cancelled reply's done
# normally follows its cancel within milliseconds on gpt, so the wait is
# normally nothing, and a character must never be muted by its own memory. An
# operation whose reply never ends, or whose deletes are never acked, is given
# up after MEMORY_OP_TTL_S, touching nothing more (member_memory_skipped).
MEMORY_SETTLE_S = float(setting("REALTIME_MEMORY_SETTLE_S", "1.0"))
MEMORY_OP_TTL_S = float(setting("REALTIME_MEMORY_OP_TTL_S", "10"))

# The event_id prefix of every memory frame (_send_memory), and the one way
# an error is told to be a memory frame's (_memory_error_owner). Measured
# 2026-10-01 on gpt-realtime-2.1: the gateway echoes our event_id on its
# errors (a refused delete as item_delete_invalid_item_id, a refused anchored
# create as item_create_invalid_previous_item_id). Nothing else of ours sends
# an event_id, so an error under this prefix is ours even after its frame has
# had its answer, and an error without one is never claimed: the guesses
# that stood in for the echo before it was measured (an id of ours in the
# message, an item parameter, any item-shaped error) could only ever claim an
# error that was NOT ours, and did, in review (a told note's refusal taken
# for the delete's, which resent the delete and later the heard words twice).
_MEMORY_EID = "rfm_"
# A reply open on the gateway for longer than this is taken to have ended
# without a done (an errored reply): it no longer holds an operation back.
_OPEN_REPLY_MAX_S = 30.0

# A reply THIS bridge asked for (commit_turn / request_response / a room's
# give_floor) that has produced nothing at all — no response.created, no
# delta — for this long is not coming. Measured live on
# nto.gemini-live-2.5-flash with a hesitant participant: 4 of 21 sessions had
# a turn where the commit+create drew no frame of any kind, and every one of
# them sat until RESPONSE_STALL_S (45 s) called it dead — 47 s of a character
# that had "stopped hearing" the participant. A healthy reply's first frame
# follows the request within ~0.3-2.6 s here, so ten seconds of nothing is
# not a slow reply. The bridge then hands the turn back to the runner as
# `reply_missing`; the runner may ask once more with a user TEXT item
# (UNANSWERED_NUDGE), which is the one thing measured to draw a reply out of
# this gateway after it has ignored a create, and which the record shows.
# RESPONSE_STALL_S still stands behind it for replies the runner did not
# request (auto-fired ones have output by definition, so they are covered by
# AUDIO_ABSENT_S instead).
# Six seconds, down from ten (2026-09-14, second live round with the
# researcher's own hesitant lines): across eleven live encounters every reply
# that did begin had its first frame within 2.6 s of the request, and in every
# 1:1 encounter longer than ~90 s the gateway went silent for good — no frame
# of any kind, then the TCP connection dropped 22-38 s later with no close
# frame. Ten seconds of waiting on a socket that will never answer is dead air
# charged to the participant; six is still more than twice the slowest healthy
# reply.
REQUEST_UNANSWERED_S = float(setting("REALTIME_REQUEST_UNANSWERED_S", "6"))
# A REPLAYED line (replay_input) that draws nothing at all for this long has
# gone into a dead socket: live, a replayed line on a socket that was alive
# had its transcript back within a second and its reply within 2.6 s, and the
# sockets that answered nothing were dropped by the gateway 5-15 s later. The
# runner rebuilds the session on this bar rather than the 8 s audio bar, and
# replays the line once more into the new one.
REPLAY_UNANSWERED_S = float(setting("REALTIME_REPLAY_UNANSWERED_S", "4"))
UNANSWERED_NUDGE = setting(
    "REALTIME_UNANSWERED_NUDGE",
    "(They have just spoken and are waiting for you to answer.)",
)
# The function_call_output a held end_conversation call is answered with
# (pipeline 2026-09-28a): in the last interaction nothing ends the encounter
# before the ceiling, so the character is told the conversation goes on and
# not to call the tool again yet. Worded from the native-audio measurement
# on fix/gemini-native 69e6fbb (an output alone made that model speak and
# answer the next turns, 5/5), for a route that is then asked for the reply:
# on gpt it follows the character's own last line, so it says to carry on
# rather than to answer again. Never spoken; on the record in
# tool_call_answered.
TOOL_CALL_CONTINUES = setting(
    "REALTIME_TOOL_CALL_CONTINUES",
    "(Not ended: they are still here and the conversation goes on. Keep "
    "talking with them, out loud and in character, picking up where you left "
    "off. Do not call end_conversation again yet.)",
)
# How many times one encounter may rebuild a 1:1 gateway session that the
# GATEWAY closed under it. A close we did not ask for used to end the encounter
# on the participant's screen with a "connection lost" card; the second such
# card hides the retry. Two rebuilds per encounter is the budget; a gateway
# that drops a third socket has stopped being usable.
RECONNECT_LIMIT = int(setting("REALTIME_RECONNECT_LIMIT", "2"))


def _ws_url(model: str) -> str:
    base = GATEWAY.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
    return f"{base}/v1/realtime?model={model}"


# How loud a room has to be before the fixed VAD threshold stops meaning
# anything. A participant wearing headphones in a room with a fan sits at an
# RMS the shipped threshold (500, -36 dBFS) calls speech CONTINUOUSLY: measured
# offline on the shipped detector, steady noise at RMS 600 opened a turn every
# 260 ms, forever. That is not a cosmetic fault. Every one of those is a
# `speech_started`, and `speech_started` while a character is talking is a
# barge-in: _client_to_model cancels the reply and the page throws away every
# audio buffer it had already scheduled. The participant hears a good sentence
# stop dead, which is exactly what the researcher reported hearing.
#
# So the floor is measured rather than assumed: the quietest 20 ms in the last
# `VAD_FLOOR_WINDOW_MS` is what this room sounds like when nobody is talking,
# and speech has to clear it by `VAD_NOISE_MARGIN`. A windowed MINIMUM is used
# rather than an average because speech is gappy — the stops between words fall
# to the bed — so a window that is full of talking still reports the bed, and
# the floor cannot be dragged up by the very speech it is supposed to let
# through. VAD_MAX_THRESHOLD is the backstop for the one case that argument
# does not cover (a speaker with no gaps at all for the whole window): however
# loud the room is measured to be, the bar never rises above a level ordinary
# speech clears anyway, so a bad floor estimate can never make the participant
# uninterruptible. Set VAD_NOISE_MARGIN to 0 to switch the adaptation off and
# get the fixed threshold back exactly.
VAD_FLOOR_WINDOW_MS = int(setting("VAD_FLOOR_WINDOW_MS", "2500"))
VAD_NOISE_MARGIN = float(setting("VAD_NOISE_MARGIN", "3.0"))
VAD_MAX_THRESHOLD = int(setting("VAD_MAX_THRESHOLD", "2500"))
# The separate, stricter bar a barge-in has to clear; see `barge_in` below.
VAD_BARGE_RMS = int(setting("VAD_BARGE_RMS", "1000"))
# BARGE_IN_MS is origin/main's name for this same bar, where it stood alone at
# a fixed 600 ms with no loudness gate beside it. It is still honoured — as the
# fallback for VAD_BARGE_MS, so an operator who had exported it is changing the
# sustained-speech bar and not setting an inert variable — but the shipped
# default is 300 ms, because here the bar is one of a PAIR: a frame counts
# towards it only once it has also cleared VAD_BARGE_RMS, and 300 ms of speech
# that loud is a firmer signal than 600 ms of anything at all. Live, that pair
# cancelled the speaker on 6 of 12 deliberate interjections against 2 of 9 for
# the single bar it replaced. BARGE_IN_MS=600 with VAD_BARGE_RMS=0 puts the
# duration back where origin/main had it and drops the extra loudness gate to
# the ordinary speech bar, which is as close to the old rule as this detector
# gets: the old one timed from speech_started, this one counts qualifying
# frames and decays them.
VAD_BARGE_MS = int(setting("VAD_BARGE_MS", setting("BARGE_IN_MS", "300")))
# The third, LOOSEST bar: "is there anything on the microphone that could be a
# voice?" It opens no turn and cuts nobody off; its one job is to keep the
# audio-recovery retry (see AUDIO_RETRY_QUIET_S) from re-speaking a line on
# top of a participant the gateway can hear and this detector's turn bar
# cannot. Measured: speech scaled to RMS 250-450 (under the 500 turn bar) was
# transcribed by Gemini every time and interrupted the character every time.
# The bar is the larger of a fixed floor, a fraction of the turn bar, and a
# multiple of the room's measured noise floor, so room tone alone does not
# hold it up for good; when it IS held up, the cost is a retry not issued,
# which is the behaviour before the retry existed.
VAD_HINT_RMS = int(setting("VAD_HINT_RMS", "160"))
VAD_HINT_RATIO = float(setting("VAD_HINT_RATIO", "0.4"))
VAD_HINT_FLOOR_MARGIN = float(setting("VAD_HINT_FLOOR_MARGIN", "2.0"))
# ...and sustained for this long, with the same frame-by-frame decay the barge
# bar uses, so a keyboard click or a chair (40 ms bursts, however loud) is not
# a voice: on the typing bed a per-frame hint was up 8% of the time with nobody
# speaking, which with the window below is "always". A soft voice clears 120 ms
# in its first syllable, a sixth of the time the gateway takes to act on it.
VAD_HINT_MS = int(setting("VAD_HINT_MS", "120"))
# How long after the last hinted frame the participant still counts as active.
# Covers the 0.3-0.5 s holes the turn detector's `speaking` has inside every
# utterance (measured) and the beat between two of the participant's sentences.
VAD_HINT_WINDOW_S = float(setting("VAD_HINT_WINDOW_S", "1.0"))


@dataclass
class SilenceDetector:
    """End-of-turn detection, because the gateway does not do it for us.

    Speech is detected on RMS energy; a turn ends after `silence_ms` of quiet
    following speech. `min_speech_ms` keeps a cough or a door slam from opening
    a turn that immediately closes.

    Two things here exist because the same mark, `speech_started`, does two
    jobs: it opens the participant's turn, and — while a character is speaking —
    it cuts that character off mid-sentence. The second job is far less
    forgiving than the first, and the detector that was good enough for the
    first was cutting good speech off.

      * The bar adapts to the room (see VAD_FLOOR_WINDOW_MS above), so a fan or
        an air handler is not heard as a person talking.
      * Partial speech decays continuously rather than being reset only after a
        full `silence_ms` of UNBROKEN quiet. The old rule zeroed `_silence_ms_run`
        on every frame over the bar, so noise that recurred even once a second —
        typing, a squeaky chair — never got its 900 ms of quiet and accumulated,
        one 40 ms click at a time, until it crossed min_speech_ms and cancelled
        whoever was speaking. Measured on the shipped detector: keyboard clatter
        opened a turn every 2 s, indefinitely.

    `barge_in` is the third piece and the one that protects the reply directly:
    a stricter test, applied only where a false positive costs the participant
    the rest of a sentence. Nothing about interruption is made slower or harder
    for a person who actually speaks — the measured cost is one extra frame or
    two on a real interjection — and `feed`'s own marks are untouched, so turn
    detection and the "your turn" cue behave exactly as before.
    """

    threshold: int = field(default_factory=lambda: int(setting("VAD_RMS_THRESHOLD", "500")))
    silence_ms: int = field(default_factory=lambda: int(setting("VAD_SILENCE_MS", "900")))
    min_speech_ms: int = 250
    rate: int = CLIENT_RATE

    # Room-noise adaptation. Defaults come from the module constants so a
    # deployment can turn the whole thing off with one env var, and so a test
    # can build a detector with the old fixed-threshold behaviour by passing
    # noise_margin=0.
    floor_window_ms: int = field(default_factory=lambda: VAD_FLOOR_WINDOW_MS)
    noise_margin: float = field(default_factory=lambda: VAD_NOISE_MARGIN)
    max_threshold: int = field(default_factory=lambda: VAD_MAX_THRESHOLD)
    barge_rms: int = field(default_factory=lambda: VAD_BARGE_RMS)
    barge_ms: int = field(default_factory=lambda: VAD_BARGE_MS)
    hint_rms: int = field(default_factory=lambda: VAD_HINT_RMS)
    hint_ratio: float = field(default_factory=lambda: VAD_HINT_RATIO)
    hint_ms: int = field(default_factory=lambda: VAD_HINT_MS)
    hint_window_s: float = field(default_factory=lambda: VAD_HINT_WINDOW_S)

    speaking: bool = False
    # When a frame last cleared the hint bar (see VAD_HINT_RMS), wall clock,
    # and how loud it was. Read through `active_within`; never a mark.
    last_hint_at: float = 0.0
    last_hint_rms: int = 0
    # True on the frame where this turn's speech becomes loud enough and
    # sustained enough to justify cutting a character off, and for as long as
    # the participant keeps talking. Read by the runner's barge-in branches;
    # `feed`'s return value is deliberately not overloaded with it, because the
    # two decisions happen at different moments and the marks are a contract
    # with the rest of the runner.
    barge_in: bool = False
    _speech_ms: float = 0.0
    _silence_ms_run: float = 0.0
    _barge_ms_run: float = 0.0
    _hint_ms_run: float = 0.0
    _floor: list = field(default_factory=list)
    _floor_len: int = 0

    # Observation only: positions refer to samples passed to feed, not wall time.
    _trace_samples: int = 0
    _trace_last_voiced: int = 0
    _trace_end: dict = field(default_factory=dict)

    def _trace_frame(self, samples: int, voiced: bool) -> None:
        try:
            self._trace_samples += samples
            if voiced:
                self._trace_last_voiced = self._trace_samples
        except Exception:  # noqa: BLE001 - observation cannot affect VAD
            pass

    def _trace_detection(self) -> None:
        try:
            self._trace_end = {
                "detected_mono": time.monotonic(),
                "trailing_silence_samples": self._trace_samples - self._trace_last_voiced,
                "last_voiced_sample": self._trace_last_voiced,
                "detected_sample": self._trace_samples,
                "sample_rate_hz": self.rate,
                "estimate": "sample_position",
            }
        except Exception:  # noqa: BLE001 - observation cannot affect VAD
            pass

    def _note_level(self, rms: int, chunk_ms: float) -> None:
        """Keep the last `floor_window_ms` of levels, for the room's floor."""
        if self.noise_margin <= 0 or chunk_ms <= 0:
            return
        self._floor_len = max(1, int(self.floor_window_ms / chunk_ms))
        self._floor.append(rms)
        if len(self._floor) > self._floor_len:
            del self._floor[:len(self._floor) - self._floor_len]

    def effective_threshold(self) -> int:
        """The level speech has to clear right now.

        The fixed threshold until the window has actually seen `floor_window_ms`
        of audio: an estimate from a part-full window is an estimate made
        entirely of whatever is happening at that second, and at the start of an
        encounter that is as likely to be the participant saying hello as it is
        to be the room.
        """
        if (self.noise_margin <= 0 or not self._floor
                or len(self._floor) < self._floor_len):
            return self.threshold
        adaptive = int(min(self._floor) * self.noise_margin)
        return max(self.threshold, min(adaptive, self.max_threshold))

    def hint_threshold(self) -> int:
        """The level a frame has to reach to count as "possibly a voice".

        Lower than the turn bar by design (see VAD_HINT_RMS), but never lower
        than twice what this room measures as silence, so steady room tone
        cannot keep the participant permanently "active"."""
        bar = self.effective_threshold()
        floor = 0
        if (self.noise_margin > 0 and self._floor
                and len(self._floor) >= self._floor_len):
            floor = min(self._floor)
        return max(self.hint_rms, int(bar * self.hint_ratio),
                   int(floor * VAD_HINT_FLOOR_MARGIN))

    def active_within(self, seconds: Optional[float] = None) -> bool:
        """Is the participant talking, or has anything voice-like reached the
        microphone in the last `seconds` (default: hint_window_s)?

        `speaking` alone was the guard on the audio-recovery retry, and it has
        two holes a retry fell through live: it comes up min_speech_ms after a
        voice starts, and it drops for 0.3-0.5 s inside an ordinary utterance.
        This answers the looser question the retry actually needs answered."""
        if self.speaking:
            return True
        window = self.hint_window_s if seconds is None else seconds
        return self.last_hint_at > 0.0 and (time.time() - self.last_hint_at) <= window

    def feed(self, pcm: bytes) -> Optional[str]:
        """Returns 'speech_started', 'turn_ended', or None."""
        if not pcm:
            return None
        chunk_ms = len(pcm) / 2 / self.rate * 1000.0
        rms = _rms(pcm)
        bar = self.effective_threshold()
        self._trace_frame(len(pcm) // 2, rms >= bar)
        if rms >= self.hint_threshold():
            self._hint_ms_run += chunk_ms
            if self._hint_ms_run >= self.hint_ms:
                self.last_hint_at = time.time()
                self.last_hint_rms = rms
        else:
            self._hint_ms_run = max(0.0, self._hint_ms_run - chunk_ms)
        self._note_level(rms, chunk_ms)

        # The barge-in bar, tracked on every frame so it is current whenever a
        # character starts speaking. Loud enough AND sustained: a door slam
        # clears the level and not the duration, a fan clears neither once the
        # floor is known, and keyboard clatter clears the level in 40 ms bursts
        # that the same decay below takes back before they add up.
        if rms >= max(bar, self.barge_rms):
            self._barge_ms_run += chunk_ms
        else:
            self._barge_ms_run = max(0.0, self._barge_ms_run - chunk_ms)
        self.barge_in = self._barge_ms_run >= self.barge_ms

        if rms >= bar:
            self._silence_ms_run = 0.0
            self._speech_ms += chunk_ms
            if not self.speaking and self._speech_ms >= self.min_speech_ms:
                self.speaking = True
                return "speech_started"
            return None

        if self.speaking:
            self._silence_ms_run += chunk_ms
            if self._silence_ms_run >= self.silence_ms:
                self._trace_detection()
                self.speaking = False
                self._speech_ms = 0.0
                self._silence_ms_run = 0.0
                self._barge_ms_run = 0.0
                self.barge_in = False
                return "turn_ended"
            return None

        # Not speaking and below the bar: decay any partial speech, frame by
        # frame, so noise that recurs faster than `silence_ms` cannot accumulate
        # towards min_speech_ms. Real speech outruns the decay comfortably — the
        # stops inside a word are tens of milliseconds against hundreds of
        # milliseconds of voicing — so the cost to a genuine interjection is a
        # frame or two, measured.
        self._silence_ms_run += chunk_ms
        self._speech_ms = max(0.0, self._speech_ms - chunk_ms)
        return None

    def reset(self) -> None:
        self.speaking = False
        self.barge_in = False
        self._speech_ms = 0.0
        self._silence_ms_run = 0.0
        self._barge_ms_run = 0.0
        self._hint_ms_run = 0.0
        # The room's noise floor is a property of the room, not of the turn, and
        # it takes floor_window_ms to re-learn. Deliberately kept.


class RealtimeVoiceSession:
    """One live conversation with the agent.

    Emits dicts: {"type": "user_transcript"|"agent_transcript_delta"|
    "agent_transcript"|"agent_audio"|"response_done"|"cancelled_output"|
    "error", ...}
    Audio is PCM16 resampled to the client's rate.

    A room member with `track_items` set (GroupRoom.open, gpt route, pipeline
    2026-10-01a) also emits its memory operations' outcomes: "memory_op" (a
    reply's items deleted / replaced by its heard words, or a told line
    corrected), "memory_op_error" (the gateway refused one of those frames;
    never an `error`, never the end of a reply), "memory_op_late" /
    "memory_op_waited" (a reply-start that went before / waited for one),
    "memory_op_skipped" (given up, nothing touched) and
    "memory_reply_unplayed" (a reply discarded the moment it was named,
    never relayed). Untracked sessions, every 1:1 one among them, never do.
    """

    def __init__(
        self,
        instructions: str,
        *,
        model: Optional[str] = None,
        voice: str = VOICE,
        tools: Optional[list] = None,
        api_key: Optional[str] = None,
    ) -> None:
        self.instructions = instructions
        # Read at call time, not bound as a default argument: MODEL is the one
        # clock the runner and the room read on every call
        # (realtime_voice_session.realtime_model, group_room._configured_model),
        # and a default bound at import disagreed with both the moment the
        # process's model was changed after import.
        self.model = model or MODEL
        self.voice = voice_for_model(voice, model)
        self.tools = tools or []
        self.api_key = api_key or gateway_api_key()
        self.session_id: Optional[str] = None
        self.ws: Optional[websockets.WebSocketClientProtocol] = None
        # The connect-time `turn_detection` dict to send, where the family's
        # row does not already force `null`. Left UNSET the payload carries no
        # such key, exactly as before this attribute existed — a session built
        # for nobody in particular stays bare, and the tests that pin the bare
        # payload stay true. The runner and the room set it from
        # `end_of_turn_for(model)` on every session they open (see the gemini
        # row for the measurement). Settable after construction, like `model`,
        # because the factories this project's tests and harnesses hand the
        # room take (instructions, voice, tools) and nothing else.
        self.turn_detection: object = _UNSET
        # True while a reply THIS bridge asked for (request_response, a retry,
        # a prompt) is waiting for its first frame; False for auto-fired ones
        # and once anything arrives. What REQUEST_UNANSWERED_S is measured on.
        self._requested = False
        # How many times connect() has been called on this object after the
        # first: the runner's reconnect-after-gateway-close counts through it.
        self.reconnects = 0
        # Audio appended since the last commit. The bridge kills a session
        # that commits an empty buffer, so give_floor checks this first; it
        # is zeroed when a bridge auto-fired response consumes the buffer.
        self.pending_input = 0
        # None: follow self.model (see the input_rate property). Set only by a
        # caller that means to pin a rate, as the legacy-rate probes do.
        self._input_rate: Optional[int] = None
        self._in_resample_state = None
        # Participant-turn integrity (issues #21, #24). `voiced_bar` is set by
        # the runner to its VAD's effective_threshold, the bar a frame has to
        # clear to count as someone speaking at that moment; None (a room
        # member, a harness) counts nothing. `_voiced_ms` is the voiced audio
        # appended since the last commit or clear, measured on the frames as
        # the page sent them, before the resample.
        #
        # `_commit_tags` holds one dict per commit THIS bridge sent, waiting
        # for the gateway's input_audio_buffer.committed to name its item;
        # `_item_tags` then maps that item_id to the tag, so the transcript
        # of a probe pad or a replayed line can be told from the
        # participant's own turn when it arrives. Kept only where the buffer
        # is ours alone (owns_input_buffer): on a family whose own turn
        # detection commits, the gateway's commits interleave with ours and a
        # first-in-first-out pairing would put one turn's tag on another.
        #
        # `commits` counts commits sent; `_restart_mark` is its value at the
        # last restart_input, so a restart happens at most once per commit.
        self.voiced_bar: Optional[Callable[[], int]] = None
        # When the runner's VAD last marked the participant's speech starting
        # (wall clock), set by the runner beside voiced_bar; what a commit's
        # tag dates the participant's line by (issue #50; _tag_commit).
        self.speech_began: Optional[Callable[[], float]] = None
        # Called with each participant commit's tag as it goes out (not a
        # probe's), set by the runner beside voiced_bar: the moment the speech
        # check starts hearing the commit again, before its transcript is back
        # (server/speech_check.py; pipeline 2026-09-30a). Whatever it adds to
        # the tag rides on the transcript's event.
        self.on_commit: Optional[Callable[[dict], None]] = None
        self._voiced_ms = 0.0
        # Where in the buffer the voice sits (P6 review, pipeline
        # 2026-09-24b): ms of audio appended since the last commit or clear,
        # and the offsets of the first voiced frame's start and the last
        # voiced frame's end in it. The rate gate reads the span between the
        # two (see implausible_rate); None until a voiced frame arrives.
        self._appended_ms = 0.0
        self._voiced_first_ms: Optional[float] = None
        self._voiced_last_ms: Optional[float] = None
        # The audio itself, as the page sent it (CLIENT_RATE, before the
        # resample), since the last commit or clear, where the buffer is ours
        # alone: what a commit's transcript is heard again from
        # (server/speech_check.py; pipeline 2026-09-30a). The latest
        # COMMIT_AUDIO_KEEP_S of it.
        self._commit_audio = bytearray()
        # When the latest commit of any kind (turn, probe, replay) went out,
        # so the runner can tell that a reply in flight answers a LATER
        # commit than the one it is withdrawing (see last_commit_at).
        self._last_commit_at = 0.0
        self._commit_tags: list = []
        self._item_tags: dict = {}
        self._saw_committed = False
        self.commits = 0
        # -1: a socket that has never committed is as restartable as one
        # that just did. What it holds before the participant's first
        # speech_started is whatever the microphone sent while nobody spoke.
        self._restart_mark = -1
        # A response the bridge started on its own (after speech + silence),
        # as opposed to one we asked for. Tracked separately from
        # _response_active so group-room suppression behaviour is unchanged.
        self.autofire_active = False
        self._last_output_at = 0.0
        self._resample_state = None
        self._agent_buffer = ""
        self._response_active = False
        # When the in-flight reply was asked for, and whether anything has come
        # back for it yet. Only ever read through _response_stalled() and only
        # ever cleared through _end_response(), so a reply that dies without a
        # response.done cannot leave a latch behind — the failure that muted an
        # encounter for good.
        self._response_started_at = 0.0
        self._response_saw_output = False
        # Whether THIS reply's audio stream was ever properly closed.
        #
        # On nto.gemini-live-2.5-flash through this gateway, 21 of 191 live
        # replies (11%; 4 of 11 in the worst single encounter) stopped sending
        # audio deltas mid-cadence and emitted a bare `response.done` — usually
        # two of them — with none of response.output_audio.done,
        # response.content_part.done or response.output_item.done behind it. The
        # transcript for such a reply is COMPLETE, so the turn is recorded as a
        # whole sentence while 0.4-0.9 s of voice was delivered for 7 to 13
        # words, and the participant hears the line stop dead. Nothing in this
        # bridge could see that: response.done is read as a clean reply boundary
        # and the turn is finalised on it.
        #
        # It is upstream — the runner forwarded byte for byte what it received
        # on all 191 — so this cannot be repaired here. It can be told apart
        # from a fault of ours, which is what the flag is for: it rides out on
        # response_done and the runner keeps it beside the turn's own delivered
        # audio, so a short turn says which side of the gateway lost it.
        self._response_audio_seen = False
        self._response_audio_closed = False
        # This reply's own transcript and its own gateway audio, kept per reply
        # so response.done can ask the one question that identifies the
        # truncation above: is this enough voice for these words? Reasoned in
        # words per second against the reply's OWN text (turn_audio.shortfall,
        # the same arithmetic the post-hoc scan uses), never in absolute
        # seconds, so "Okay." at 0.4 s is complete and 13 words at 0.92 s is not.
        self._response_text = ""
        self._response_audio_bytes = 0
        # Instrumentation only (issue #25 / #23); nothing below reads these to
        # decide anything. `first_audio_at` is the wall-clock moment the first
        # audio delta of the latest reply reached this bridge, read by the
        # runner's turn_timing as `first_audio_from_gateway`. It is NOT cleared
        # when a reply ends: a room member's held reply is relayed to the page
        # after its response.done, and its first audio is still this one.
        # `_first_audio_key` names the reply it belongs to, so a reply the
        # gateway starts without closing the last one still gets its own.
        # `_response_output_items` counts response.output_item.added for the
        # reply in flight, the fallback when response.done carries no
        # `output` list (gpt-realtime-2.1 answers in TWO items on about half
        # its replies, which is issue #23's lost-first-part bug).
        self.first_audio_at: Optional[float] = None
        self._first_audio_key = None
        self._response_output_items = 0
        # Whether the reply in flight made a function call, which is a reply
        # with no voice and no words that is NOT a lost one (see _undelivered).
        self._response_called = False
        # The recovery's books. `_retries_this_turn` is reset by every commit
        # (a new participant turn) and by a reply the gateway starts on its own,
        # and incremented only by retry_response, so a turn can be re-asked
        # AUDIO_RETRY_LIMIT times and no more. `_retry_in_flight` marks the
        # reply now streaming as that retry, so its response_done can say so and
        # the record can show whether the second attempt was heard whole.
        # `_cancelled_by_us` is the exclusion that keeps a barge-in from being
        # read as a truncation: a reply the participant cut off (or a room
        # suppressed) also ends in a bare response.done with the audio stream
        # never closed, and re-speaking it would undo the interruption the
        # participant meant. Set by cancel_response, cleared when the next reply
        # or the next commit begins.
        self._retries_this_turn = 0
        self._retry_in_flight = False
        self._cancelled_by_us = False
        # When the participant last had the floor by talking, as seen by the
        # runner's own VAD through `participant_speaking`. The audio-absent
        # clock counts from the later of this and the reply's last output.
        self._audio_absent_hold = 0.0
        # Set by the runner, which owns the microphone's VAD: a callable that
        # answers "is the participant talking, or has anything voice-like
        # reached the microphone in the last second?" (SilenceDetector
        # .active_within). None means unknown, which is read as no.
        self.participant_speaking: Optional[Callable[[], bool]] = None
        # The gateway names its replies, and the names are what tell a
        # response.done that ends THIS reply from the three other kinds it
        # sends, all measured live on nto.gemini-live-2.5-flash:
        #
        #   * a second done, 0-11 ms after every bare one, whose id was never
        #     response.created (29 of 29 bare dones). Read as a reply boundary
        #     it ended the retry just issued for the truncated reply, so the
        #     retry's real answer arrived as a gateway-started reply, reset the
        #     per-turn budget, and the same turn was retried again - without
        #     bound (seven retries on one participant turn, replayed).
        #   * a late done, 1.6-3.1 s after a reply's own, again with a fresh id.
        #     Landing while the NEXT reply streamed it was judged against that
        #     reply's words-so-far, called truncated, and the healthy reply was
        #     stopped on the page and re-spoken from the start.
        #   * the done of a reply we cancelled (a barge-in, a room suppression),
        #     which can arrive after the participant's next commit - by which
        #     time the per-commit `_cancelled_by_us` reset had already forgotten
        #     the cancel, and the line the participant cut off was re-spoken.
        #
        # So: `_response_created_id` is the reply now in flight (None while a
        # request or a retry is waiting for its response.created); a done for
        # any other id never touches the in-flight state. One never created on
        # this socket is a phantom and is dropped; one created earlier is
        # yielded as `stale` so the runner can clear a latch on it but not
        # close a turn. A socket that never names replies at all (a fake, or
        # a gateway that omits response.created) keeps the old rule: every
        # done ends whatever is in flight.
        self._response_created_id: Optional[str] = None
        # Extra seconds REQUEST_UNANSWERED_S waits for the reply in flight,
        # set by a commit-only room grant for its own ROOM_GRANT_UNANSWERED_S
        # window (see expect_commit_reply) and put down with the reply.
        self._request_hold_s = 0.0
        self._names_replies = False
        self._created_ids: set = set()
        self._cancelled_ids: set = set()
        # The replies cancel_response stopped whose tail is being DISCARDED
        # (see cancelled_output_discard), each with what has been dropped so
        # far, for the cancelled_output event its response.done hands on.
        # A subset of _cancelled_ids: retry_response and replay_input cancel
        # too, but there the gateway can answer the retry by resuming the
        # cancelled reply under its own id (see the delta branch of events()),
        # and that answer is the line the participant is waiting for.
        # `_discarded_done` keeps the names of the ones already closed, so a
        # frame that trails their response.done is dropped too, not relayed.
        self._discard_ids: dict = {}
        self._discarded_done: dict = {}
        # A barge-in during a retry's window, after its response.create and
        # before its response.created: there is no name yet to discard, so
        # the NEXT reply created is the one cut off (see cancel_response).
        # `_retry_head_id` is the reply the retry abandoned, which the
        # gateway may answer by resuming (the delta branch of events()).
        self._discard_next_created = False
        self._retry_head_id: Optional[str] = None
        # cancel_unheard_reply cancelled a reply the gateway had not named
        # yet (`_unnamed_cancel`), and the gateway then said
        # response_cancel_not_active: the cancel reached it before the reply
        # existed, so the reply it creates next is live and has to be
        # cancelled again once named (`_recancel_on_created`). See events().
        self._unnamed_cancel = False
        self._recancel_on_created = False
        # A reply the gateway delivers as several output items (3 of 6 probe
        # replies on gpt-realtime-2.1, diag track3 fake_two_items): each
        # item's whole line, in order, under the reply it belongs to, so the
        # agent_transcript handed on is the whole reply and not the last item.
        # `_delta_item` is the item the last transcript delta belonged to.
        self._item_rid: Optional[str] = None
        self._item_lines: dict = {}
        self._delta_item: Optional[str] = None
        self.phantom_dones = 0
        self.stale_dones = 0
        # A truncation verdict being held for AUDIO_RETRY_QUIET_S (see the
        # constant). None when nothing is held.
        self._deferred: Optional[dict] = None
        # True while the gateway is streaming a reply's transcript a SECOND
        # time inside the same response (see the delta branch of events());
        # the counter is for the record.
        self._restreaming = False
        self.transcript_restreams = 0
        # True while the reply in flight was asked for with the participant's
        # own replayed audio (see replay_input and REPLAY_UNANSWERED_S).
        self._replay_in_flight = False
        # True once close() has been called on the CURRENT socket. A socket WE
        # closed (a character switch closes the outgoing session deliberately)
        # is an ordinary end of the pump, not a fault, and must not be reported
        # as one; a socket the gateway closed always is. Scoped to one socket,
        # not to this object: connect() puts it back down, because a latch with
        # no clearing path is what muted an encounter for good once already
        # (see _end_response), and this one would swallow every genuine gateway
        # close on a reconnected session.
        self._closing = False
        self._done_ids: set = set()
        # Steering honesty. `last_update_acked` is the answer to "did the last
        # brief actually arrive": True/False/None with the meanings in the
        # module docstring, kept as an attribute as well as returned because
        # the runner reads it either way. `_update_ack` is how events() — the
        # only reader of this socket — hands the answer back, and
        # `_events_running` is how update_instructions knows whether anyone is
        # listening for it at all; without that check a session nobody is
        # draining would report every direction as refused, which is a
        # different and equally false claim.
        self.last_update_acked: Optional[bool] = None
        self.unacked_updates = 0
        self._update_ack = asyncio.Event()
        self._events_running = False
        # Sends that went nowhere because the socket was already gone. Counted
        # rather than raised; see _send.
        self.send_failures = 0
        self.last_send_error = ""
        self.debug_log: list | None = [] if os.getenv("RT_DEBUG") else None
        # Room memory hygiene (pipeline 2026-10-01a; see room_cut_memory).
        # Configuration, set by GroupRoom.open on its gpt members before
        # connect() and never reset by it: `track_items` turns on the item
        # mirror and the delete/insert operations below, `nudge_role` is the
        # role prompt_response gives a retry's nudge. A session nobody
        # configures, which is every 1:1 session and every test double,
        # tracks nothing and sends exactly the frames it always did.
        self.track_items = False
        self.nudge_role = "user"
        # CASCADE_ROOM_MEMORY as read when this member was configured
        # (GroupRoom._configure_memory, 11-16b); None where nobody did.
        self.cascade_room_memory: Optional[bool] = None
        self.memory_errors = 0
        self.memory_late = 0
        # The task iterating events(): the ordering gate must never wait from
        # inside it, because events() is suspended at a yield there and the
        # frame that would release the wait can only be read by it.
        self._events_task: Optional[asyncio.Task] = None
        self._memory_idle = asyncio.Event()
        self._reset_memory()

    @property
    def input_rate(self) -> int:
        """The rate participant audio goes on the wire at, for THIS session's
        model, read when it is used.

        It was computed once in __init__ from the `model` ARGUMENT, and the
        runner and the room build every session without one (the model comes
        from MODEL, or is settled on the object afterwards; see
        GroupRoom._new_session). input_rate_for_model(None) is CLIENT_RATE, so
        every production session sent 16 kHz whatever its row said, and the
        gpt row's 24 kHz (pipeline 2026-09-23b, issue #21) reached only
        sessions built with an explicit model, as the P1 probes were: the
        gateway went on hearing participants 1.5x fast while provenance said
        24000. Found 2026-09-23 when a probe pad of 3200 bytes was committed
        unresampled and refused as 66.67 ms (input_audio_buffer_commit_empty)
        in a local run of the real runner."""
        if self._input_rate is not None:
            return self._input_rate
        return input_rate_for_model(self.model)

    @input_rate.setter
    def input_rate(self, rate: int) -> None:
        self._input_rate = rate

    @property
    def capabilities(self) -> RealtimeCapabilities:
        """This session's family row. Resolved on demand, not at construction:
        a caller is allowed to build a session for a model this process will
        never open, and the refusal belongs at connect()."""
        return require_capabilities(self.model)

    async def connect(self, *, open_conversation: bool = True) -> None:
        # Both of these are per-socket, and both SUPPRESS an event when set, so
        # carrying either into a new socket loses a turn silently: _closing
        # would make events() end a reconnected session without the terminal
        # error it promises, and a response id left in _done_ids would make the
        # new socket's response.done for that id a no-op, so the runner would
        # never finalise that turn. Cleared here rather than in close(), so a
        # close still reads as intentional right up to the next connect.
        self._closing = False
        self._done_ids.clear()
        self._created_ids.clear()
        self._cancelled_ids.clear()
        self._discard_ids = {}
        self._discarded_done = {}
        self._discard_next_created = False
        self._unnamed_cancel = self._recancel_on_created = False
        self._retry_head_id = None
        self._reset_items()
        self._response_created_id = None
        self._names_replies = False
        self._deferred = None
        # Commit tags name items on the OLD socket; nothing on the new one
        # will ever answer them.
        self._commit_tags = []
        self._item_tags = {}
        self._saw_committed = False
        # The item mirror and any memory operation name items of the OLD
        # conversation; a new socket is a new, empty one.
        self._reset_memory()
        self._reset_voice_count()
        self._restart_mark = self.commits - 1
        if not self.api_key:
            raise RuntimeError("No gateway API key (set LITELLM_API_KEY)")
        # Before the socket, deliberately. A voice the family does not know is
        # not a thing the gateway will reliably tell us about after the fact:
        # gpt says invalid_value and then throws the character brief away,
        # Gemini says nothing and goes silent for good. Both look healthy from
        # every other angle, so the only place this can be caught honestly is
        # here, where it can still be a refusal rather than a bad encounter.
        # It also settles the voice ONCE: self.voice is what the record will
        # say the participant heard, so it may not stay a wish.
        self.voice = resolve_voice(self.model, self.voice)
        # websockets renamed extra_headers -> additional_headers when the new
        # asyncio client became the top-level default in 14.0; requirements
        # allow >=12, so pick the kwarg the installed version actually accepts.
        if self.capabilities.family == "cascade":
            # No socket to dial: the stand-in answers as a realtime server.
            self.ws = CascadeSocket(voice=self.voice, api_key=self.api_key,
                                    session_id=self.session_id,
                                    switches=getattr(self, "switches", None))
            attach_reply_trace(self)
            await self._send({
                "type": "session.update", "session": self._session_payload(),
            })
            return
        header_kwarg = "additional_headers"
        try:
            if int(websockets.__version__.split(".")[0]) < 14:
                header_kwarg = "extra_headers"
        except (ValueError, AttributeError):
            pass
        self.ws = await websockets.connect(
            _ws_url(self.model),
            max_size=None,
            ping_interval=20,
            **{header_kwarg: {"Authorization": f"Bearer {self.api_key}"}},
        )
        await self._send({
            "type": "session.update", "session": self._session_payload(),
        })

    def _session_payload(self) -> dict:
        """The session dict, built from the family's row and nothing else.

        FLAT, always: a nested `audio: {...}` block is the shape that leaves a
        Gemini session alive and permanently mute, and that finding stands. The
        two per-family keys go in only where the table says the family needs
        them, for the same reason — an unnecessary key on the family whose
        failure mode is silence is a risk taken for nothing.

        One builder for connect() and for update_instructions(), which is not
        tidiness. A session.update is a whole-session statement, not a patch:
        re-sending it without `turn_detection` would hand server VAD back to a
        gpt session mid-encounter and start chopping the participant's turns in
        half, which is precisely the failure the key exists to prevent, arriving
        the moment the director first steers.
        """
        caps = self.capabilities
        session: dict = {"instructions": self.instructions}
        if self.voice:
            session["voice"] = self.voice
        if self.tools:
            session["tools"] = self.tools
        if caps.needs_input_transcription:
            session["input_audio_transcription"] = {
                "model": input_transcription_model_for(caps),
            }
        # The language hint, from origin/main cabc1dd, and the reason it is not
        # optional here: our own live runs had the transcriber return a Russian
        # word and Japanese syllables from an English-speaking participant, and
        # the participant's transcript IS the measurement. Verified 2026-09-08
        # not to mute either Gemini route -- which is the one thing the gemini
        # row above warns about, so this is asserted on a measurement and not on
        # a guess. TRANSCRIPTION_LANG= (blank) sends no hint at all.
        #
        # This is _session_payload, which builds the frame for connect AND for
        # every update_instructions: the hint is therefore on every realtime
        # session this server opens, which is what it has to be, and not only on
        # the first frame of each.
        #
        # It rides on whatever input_audio_transcription the row already built,
        # so the gpt route gets {"model": "gpt-4o-transcribe", "language":
        # "en"} and the gemini routes get {"language": "en"} -- the shapes each
        # was measured with.
        lang = transcription_language()
        if lang and caps.transcription_language_hint:
            hint = dict(session.get("input_audio_transcription") or {})
            hint["language"] = lang
            session["input_audio_transcription"] = hint
        if transcription_logprobs_for(caps):
            # The transcriber's confidence, for the confidence gate
            # (voice/transcript_gates.py). On every session.update too: it is
            # a whole-session statement.
            session["include"] = [_gates.LOGPROBS_INCLUDE]
        if caps.needs_turn_detection_null:
            session["turn_detection"] = None
        elif self.turn_detection is not _UNSET:
            # The measured end-of-turn window (see the gemini row). Sent on
            # every session.update, not only the first, for the reason the
            # docstring gives: a later update without it would hand the
            # gateway's default window back and the pause split with it.
            session["turn_detection"] = self.turn_detection
        cap = max_output_tokens_for(caps)
        if cap:
            # Accepted by the bridge on the gpt route as `max_output_tokens`
            # (the older `max_response_output_tokens` is rejected as unknown).
            session["max_output_tokens"] = cap
        return session

    async def _send(self, payload: dict) -> None:
        """Put one frame on the wire, and never take the session down with it.

        A socket that dies mid-append used to raise straight out of
        `send_audio` into the runner's participant->model pump, whose one broad
        `except` records a `voice_error` and RETURNS. That ends the only
        coroutine reading the participant's microphone — for the rest of the
        encounter, across the character switch that installs a healthy new
        session, so the participant goes on talking into a browser that is
        still capturing and a server that no longer relays. In a group room it
        is worse: `GroupRoom.hear` gathers a send per member, so one dead
        member socket stops the room hearing anything.

        A dead socket is not news that has to travel by exception, either:
        `events()` is already the module's one channel for it and reports the
        close in words. So a send to a socket that has gone is counted here and
        dropped, and the encounter keeps the parts of itself that still work.
        """
        if not self.ws:
            return
        if self.track_items and (
                payload.get("type") == "response.create"
                or (payload.get("type") == "input_audio_buffer.commit"
                    and family_of(self.model or "") != "cascade")):
            # Room memory hygiene (pipeline 2026-10-01a): when this session
            # last asked for a reply, for _busy. Not a cascade commit
            # (11-16b): the stand-in starts a reply on response.create only,
            # so a commit with no create (one refused as empty, say) would
            # have read the member busy for 2 s and held its corrections.
            self._reply_start_at = time.time()
        try:
            await self.ws.send(json.dumps(payload))
        except websockets.ConnectionClosed as exc:
            self.send_failures += 1
            self.last_send_error = f"{payload.get('type')}: {exc}"

    async def update_instructions(self, instructions: str) -> Optional[bool]:
        """Re-issue the actor's brief, and say whether it arrived.

        This is how the director steers: the stage direction is appended to the
        persona before the next reply, the same contract the v1 director-actor
        loop used. Every director path in the runner comes through here, so
        what this returns is what the steering record is worth.

        True  — a `session.updated` frame came back for this update.
        False — the platform was asked and did not answer. On a family whose
                row says mid-session updates are not honoured this is known in
                advance and returned without waiting, because there is nothing
                to wait for and a study should not pay 2 s a beat to be told so
                again.
        None  — this bridge cannot tell. `events()` is the only reader of the
                socket and therefore the only place an ack can be seen; when
                nobody is draining it, "no ack observed" says something about
                this process, not about the gateway, and must not be recorded
                as a refusal.
        """
        self.instructions = instructions
        caps = self.capabilities
        self._update_ack.clear()
        failures = self.send_failures
        await self._send({
            "type": "session.update", "session": self._session_payload(),
        })
        if self.ws is None or self.send_failures > failures:
            # The frame never left. That is not "we could not tell", it is a
            # direction that certainly did not arrive, and the difference is
            # the whole point of a three-valued answer.
            self.unacked_updates += 1
            self.last_update_acked = False
            return False
        if not caps.honours_session_update:
            self.unacked_updates += 1
            self.last_update_acked = False
            return False
        if not self._events_running:
            self.last_update_acked = None
            return None
        try:
            await asyncio.wait_for(self._update_ack.wait(), UPDATE_ACK_S)
        except asyncio.TimeoutError:
            self.unacked_updates += 1
            self.last_update_acked = False
            return False
        self.last_update_acked = True
        return True

    async def send_audio(self, pcm16: bytes) -> None:
        """Append participant audio (PCM16 at CLIENT_RATE)."""
        if not pcm16:
            return
        if self.voiced_bar is not None and self.owns_input_buffer:
            # The participant's own channel only (the runner sets voiced_bar
            # on the scribe and the 1:1 session; a room member hears the room).
            self._commit_audio += pcm16
            over = len(self._commit_audio) - COMMIT_AUDIO_KEEP_S * CLIENT_RATE * 2
            if over > 0:
                del self._commit_audio[:over]
        if self.voiced_bar is not None:
            # Voiced audio since the last commit, for the transcript gate. On
            # the page's own frames (100 ms, CLIENT_RATE: pcm-worklet.js flushes
            # every 1600 samples), the granularity the
            # runner's VAD decides on. A bar that cannot be read counts
            # nothing rather than failing the append.
            try:
                ms = len(pcm16) / 2 / CLIENT_RATE * 1000.0
                if _rms(pcm16) >= self.voiced_bar():
                    self._voiced_ms += ms
                    if self._voiced_first_ms is None:
                        self._voiced_first_ms = self._appended_ms
                    self._voiced_last_ms = self._appended_ms + ms
                self._appended_ms += ms
            except Exception:  # noqa: BLE001 - never cost the participant audio
                pass
        if self.input_rate != CLIENT_RATE:
            # Through _ratecv, not audioop directly: audioop was removed in
            # Python 3.13 (PEP 594) and the CI matrix runs three Pythons. The
            # pure-Python fallback carries the same opaque state tuple.
            pcm16, self._in_resample_state = _ratecv(
                pcm16, CLIENT_RATE, self.input_rate, self._in_resample_state
            )
        self.pending_input += len(pcm16)
        await self._send({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm16).decode("ascii"),
        })

    async def inject_text(self, text: str, role: str = "user", *,
                          item_id: Optional[str] = None) -> Optional[str]:
        """Add a text item to the conversation (no reply requested).

        Used to TELL a room member what a colleague just said, in place of
        fanning that colleague's audio into its input, on the families whose
        row says relay_colleagues_as_text.

        The sibling is `prompt_response`, which sends the same item and then
        asks for a reply; this one deliberately does not, because a context
        note is not a cue to speak.

        origin/main's version of this docstring said the original Gemini route
        closes the socket with 1006 on text items. That was the 2026-08-19
        over-specified session config, not the item: re-probed 2026-09-10 and
        2026-09-14 on a flat config, plain flash accepts a user-role text item
        and answers it, first delta 0.23 s. See the accepts_text_items column
        and docs/migration-plan.md.

        `item_id` (pipeline 2026-10-01a) is the bridge's own name for the
        item, on a session that tracks its items only: GroupRoom.tell gives
        one to each told note, so that a line cut off while still playing
        after it was told in full can be corrected in place (correct_item).
        The frame is exactly the one this always sent, with no id and no
        event_id, named or not: a told note goes out on every room turn, so
        it stays the frame 28b sent (client ids are accepted, measured
        2026-10-01, but a told note does not need one).
        The gateway's own id for the note is learned from its
        conversation.item.added (_match_pending_create). Returns the name
        when the frame went out, None otherwise.
        """
        frame = {
            "type": "conversation.item.create",
            "item": {"type": "message", "role": role,
                     "content": [{"type": "input_text", "text": text}]},
        }
        if not (item_id and self.track_items):
            await self._send(frame)
            return None
        if self.ws is None:
            return None
        self._pending_creates.append((item_id, role, text))
        del self._pending_creates[:-64]
        self._optimistic_place(item_id, None, role, text, named=False)
        failures = self.send_failures
        await self._send(frame)
        if self.ws is None or self.send_failures > failures:
            self._unplace(item_id)
            return None
        return item_id

    # -- room memory hygiene (pipeline 2026-10-01a) -----------------------------
    #
    # Mechanism only; the runner decides what was heard. A tracking session
    # mirrors its conversation's items (which reply each output item belongs
    # to, and their order), and runs two operations on request:
    #
    #   forget_reply(rid, keep_text)  every MESSAGE item of reply `rid` is
    #       deleted once that reply's response.done has been seen (a
    #       cancelled reply still gets one), and `keep_text`, the heard
    #       words, is put back as one assistant output_text item where the
    #       reply was (previous_item_id = the live item before it). The
    #       measured recipe of 2026-09-30, delete then create, 3/3; never a
    #       truncate, which drops the transcript (4/4). function_call items
    #       are kept: a later function_call_output names their call_id.
    #   correct_item(item_id, text)   one item (a told note) deleted and
    #       replaced the same way.
    #
    # An operation's frames go out only while no other reply is open on that
    # session (_busy). Measured 2026-10-01: a delete and a create sent during
    # an active response were both accepted and the reply played on, but
    # waiting for that reply's done keeps the mirror's order simple, and a
    # cancel's done lands 0.10-0.24 s after the cancel (4 samples).
    # The replacement is sent only once every delete has been answered; a
    # delete the gateway refuses is sent once more, and an item refused twice
    # stays where it was. The heard words are put back only when the line's
    # first item is gone: beside a surviving first item they would give the
    # character the start of the line twice. While an operation is waiting
    # or sending, a frame that starts a reply on this session waits for it
    # (_memory_ready). Errors answering these frames, told by the event_id
    # of ours the gateway echoes (_MEMORY_EID), are routed to memory_op_error
    # before the bridge's own error handling sees them (_memory_error_owner),
    # so a refused delete never ends a reply, raises no flag and never
    # reaches the page; an error without one is never taken for theirs.

    def _reset_memory(self) -> None:
        """The per-socket item mirror and memory operations, put back to
        nothing. An operation still pending names items of a conversation
        that is going away; it is reported as skipped, never lost silently."""
        pending = list((getattr(self, "_memory_ops", None) or {}).values())
        self._reply_items: dict = {}       # rid -> [item id], output order
        self._item_info: dict = {}         # item id -> {type, role, rid, prev, text}
        self._conv: list = []              # item ids, conversation order
        self._conv_complete = True         # _conv has every item since connect
        self._dead: dict = {}              # acked delete -> its op, marking a place
        self._after_op: dict = {}          # op key -> ops whose insert waits on it
        self._reply_done_seen: dict = {}   # rid -> when its response.done came
        self._open_replies: dict = {}      # rid -> when the gateway began it
        self._reply_start_at = 0.0         # our last commit/create not yet answered
        self._memory_ops: dict = {}        # key (rid / "told:<id>") -> operation
        self._memory_done: dict = {}       # rid -> what was done to it
        self._memory_frames: dict = {}     # event_id -> who sent that frame
        self._memory_answered: dict = {}   # event_id -> its frame, answered since
        self._memory_deleting: dict = {}   # item id -> op key, delete not answered
        self._pending_creates: list = []   # (our id, role, text) not added yet
        self._id_alias: dict = {}          # our id -> gateway id
        self._ids_refused = False          # the gateway refused an id of ours
        self._grant_task = None            # the grant's task memory_settled gated
        self._grant_reported: set = set()  # op keys this grant's wait wrote down
        self._memory_outbox: list = [
            {"type": "memory_op_skipped", "response_id": op.get("response_id"),
             "kind": op.get("kind"), "why": "reconnected",
             "context": op.get("context") or {}}
            for op in pending]
        self._memory_seq = 0
        self._memory_idle.set()

    @staticmethod
    def _bound(d: dict, n: int) -> None:
        while len(d) > n:
            d.pop(next(iter(d)))

    def _gid(self, item_id: Optional[str]) -> Optional[str]:
        """The gateway's id for an item we named (see _match_pending_create)."""
        return self._id_alias.get(item_id, item_id)

    @staticmethod
    def _item_text(item: dict) -> str:
        parts = []
        for c in (item.get("content") or []) if isinstance(item, dict) else []:
            if isinstance(c, dict):
                t = c.get("transcript") or c.get("text")
                if isinstance(t, str) and t.strip():
                    parts.append(t.strip())
        return " ".join(parts)

    def _info(self, iid: str) -> dict:
        info = self._item_info.get(iid)
        if info is None:
            info = self._item_info[iid] = {}
            self._bound(self._item_info, 2048)
        return info

    def _place(self, iid: str, ev: dict) -> None:
        """Put `iid` in the mirror where the gateway says it is: after its
        `previous_item_id` when that is an item the mirror holds, else at the
        end. An item already placed moves only on such a statement, so a
        reply's output item appended on sight is put right by its own
        conversation.item.added. A null previous_item_id is not read as "the
        front": it is what the first item carries, which is the end of an
        empty mirror too, and a gateway that sent null for every item would
        otherwise reverse the mirror. Only our own "root" insert goes to the
        front (`_front`)."""
        prev = ev.get("previous_item_id")
        if ev.get("_front"):
            if iid in self._conv:
                self._conv.remove(iid)
            self._conv.insert(0, iid)
        elif prev and prev in self._conv and prev != iid:
            if iid in self._conv:
                self._conv.remove(iid)
            self._conv.insert(self._conv.index(prev) + 1, iid)
        elif iid not in self._conv:
            self._conv.append(iid)
        if len(self._conv) > 4096:
            del self._conv[:len(self._conv) - 4096]
            self._conv_complete = False

    def _optimistic_place(self, iid: str, prev: Optional[str], role: str,
                          text: str, *, named: bool = True) -> None:
        """Mirror an item we are about to create where the gateway will put
        it, at send time rather than at its conversation.item.added: two
        operations anchored on the same item in quick succession (a told
        correction and the member's own replacement) would otherwise both
        resolve to it and land in the wrong order. `named` is whether the
        frame carries this id; an item sent without one is `unconfirmed`
        (the gateway does not know it by this name) until its
        conversation.item.added aliases it, and is never an anchor or a
        delete target until then."""
        if prev == "root":
            self._place(iid, {"_front": True})
        elif prev:
            self._place(iid, {"previous_item_id": prev})
        else:
            self._place(iid, {})
        info = self._info(iid)
        info.update(type="message", role=role, text=text, prev=prev, ours=True,
                    unconfirmed=not named)

    def _unplace(self, iid: Optional[str]) -> None:
        if iid in self._conv:
            self._conv.remove(iid)
        self._pending_creates = [p for p in self._pending_creates if p[0] != iid]

    def _note_reply_item(self, rid: str, iid: str, item: dict) -> None:
        items = self._reply_items.get(rid)
        if items is None:
            items = self._reply_items[rid] = []
            self._bound(self._reply_items, 256)
        if iid not in items:
            items.append(iid)
        info = self._info(iid)
        info["rid"] = rid
        if item.get("type"):
            info["type"] = item["type"]
        if item.get("role"):
            info["role"] = item["role"]
        text = self._item_text(item)
        if text:
            info["text"] = text

    def _match_pending_create(self, item: dict) -> Optional[str]:
        """The mirror's id for an item the gateway says was added: ours when
        it carries the id we sent; ours under the gateway's own name when it
        does not, which is every told note (sent with no id) and any insert
        the gateway renamed or that went without one: the oldest create of
        ours with the same role and text is the one, and the alias is kept
        so a later correction deletes the right item."""
        iid = item.get("id")
        for i, (cid, _role, _text) in enumerate(self._pending_creates):
            if cid == iid:
                del self._pending_creates[i]
                self._info(cid)["unconfirmed"] = False
                self._ack_create(cid)
                return iid
        text = self._item_text(item)
        if iid and text and iid not in self._item_info:
            for i, (cid, role, ptext) in enumerate(self._pending_creates):
                if role == item.get("role") and ptext.strip() == text:
                    del self._pending_creates[i]
                    self._id_alias[cid] = iid
                    self._bound(self._id_alias, 256)
                    if cid in self._conv:
                        self._conv[self._conv.index(cid)] = iid
                    if cid in self._item_info:
                        self._item_info[iid] = self._item_info.pop(cid)
                    self._info(iid)["unconfirmed"] = False
                    self._ack_create(cid)
                    return iid
        return iid

    def _answered(self, eid: str) -> Optional[dict]:
        """A memory frame has had its answer (an ack, or an error under its
        event_id): out of the frames still awaited, into the bounded record of
        answered ones, so an error naming it later is still known as ours and
        what it was (_memory_error_owner)."""
        f = self._memory_frames.pop(eid, None)
        if f is not None:
            self._memory_answered[eid] = f
            self._bound(self._memory_answered, 256)
        return f

    def _ack_create(self, cid: str) -> None:
        for eid, f in list(self._memory_frames.items()):
            if f.get("op") == "insert" and f.get("item_id") == cid:
                self._answered(eid)

    def _track_items(self, etype: str, ev: dict) -> None:
        """Keep the mirror from one frame. Synchronous, yields nothing and
        raises no flag; called for EVERY parsed frame of a tracking session,
        before the cancelled-tail discard below drops any of them, so a
        cancelled reply's items are known too. Every key is read with .get():
        a reshaped frame costs the mirror one item, never the session."""
        if etype.startswith("response.") and etype.endswith(".delta"):
            # The gateway's view of which replies are open (_busy), for a
            # reply whose response.created was missed. Not for a reply whose
            # done has been seen: a cancelled reply's trailing frames are not
            # a reply resuming (the bridge's own re-bind says that one, in
            # the delta branch below).
            rid = ev.get("response_id")
            if rid and rid not in self._reply_done_seen:
                self._open_replies.setdefault(rid, time.time())
        elif etype == "response.created":
            resp = ev.get("response")
            rid = resp.get("id") if isinstance(resp, dict) else None
            if rid:
                self._open_replies[rid] = time.time()
                self._bound(self._open_replies, 64)
            self._reply_start_at = 0.0
        elif etype in ("response.output_item.added", "response.output_item.done"):
            item = ev.get("item")
            item = item if isinstance(item, dict) else {}
            rid, iid = ev.get("response_id"), item.get("id")
            if rid and etype == "response.output_item.added":
                # A reply producing: whatever we last asked for is answered.
                self._reply_start_at = 0.0
                if rid in self._reply_done_seen:
                    # A new item of a reply whose done has been seen: the
                    # gateway resuming it under its own id (a retry's answer;
                    # see the delta branch). Not done any more, so an
                    # operation on it waits for its next done (rule 1).
                    del self._reply_done_seen[rid]
                    self._open_replies[rid] = time.time()
                else:
                    self._open_replies.setdefault(rid, time.time())
            if rid and iid:
                self._note_reply_item(rid, iid, item)
                if iid not in self._conv:
                    self._place(iid, {})
        elif etype == "response.done":
            resp = ev.get("response")
            resp = resp if isinstance(resp, dict) else {}
            rid = resp.get("id") or ev.get("response_id")
            if not rid:
                return
            # The union of the two sources: a reply whose output_item.added
            # was missed is still named in full here.
            for out in resp.get("output") or []:
                if isinstance(out, dict) and out.get("id"):
                    self._note_reply_item(rid, out["id"], out)
            self._open_replies.pop(rid, None)
            self._reply_done_seen.setdefault(rid, time.time())
            self._bound(self._reply_done_seen, 256)
        elif etype in ("conversation.item.added", "conversation.item.created",
                       "conversation.item.done"):
            item = ev.get("item")
            item = item if isinstance(item, dict) else {}
            iid = self._match_pending_create(item)
            if not iid:
                return
            self._place(iid, ev)
            info = self._info(iid)
            if item.get("type"):
                info["type"] = item["type"]
            if item.get("role"):
                info["role"] = item["role"]
            if "previous_item_id" in ev:
                info["prev"] = ev.get("previous_item_id")
            text = self._item_text(item)
            if text:
                info["text"] = text
        elif etype == "input_audio_buffer.committed":
            iid = ev.get("item_id")
            if iid:
                self._place(iid, ev)
                info = self._info(iid)
                info.setdefault("type", "message")
                info.setdefault("role", "user")
                if "previous_item_id" in ev:
                    info["prev"] = ev.get("previous_item_id")
        elif etype == "conversation.item.deleted":
            iid = ev.get("item_id")
            if iid in self._memory_deleting:
                # Ours, its operation still waiting for other answers: kept
                # as the marker of where the line was until the operation
                # completes, so the heard words go where it is at THAT moment.
                self._dead[iid] = self._memory_deleting[iid]
            elif iid in self._conv:
                self._conv.remove(iid)

    def _anchorable(self, iid: str, skip) -> bool:
        return (iid not in self._memory_deleting and iid not in self._dead
                and iid not in skip
                and not (self._item_info.get(iid) or {}).get("unconfirmed"))

    def _anchor(self, iid: str, skip=()) -> tuple:
        """(previous_item_id, placement) for words put back where `iid` is:
        the nearest live item before it ("in_place"), never one being
        deleted, already deleted, or not yet known to the gateway by our
        name; the front ("root", "front") when nothing is before it; or no
        anchor at all ("end"), when the mirror does not know where it is."""
        gid = self._gid(iid)
        if gid in self._conv:
            i = self._conv.index(gid)
            for prev in reversed(self._conv[:i]):
                if self._anchorable(prev, skip):
                    return prev, "in_place"
            return ("root", "front") if self._conv_complete else (None, "end")
        prev = (self._item_info.get(gid) or {}).get("prev")
        if prev and prev in self._conv and self._anchorable(prev, skip):
            return prev, "in_place"
        return None, "end"

    def _anchor_blocker(self, iid: str, skip, own_key: str) -> Optional[str]:
        """Another operation, still running, whose deleted item lies between
        `iid` and the anchor its words would get: that operation's words go
        back first, so the two replacements land in the order of the items
        they replace (a told note and the member's own reply right after it,
        corrected at once, whichever was asked for first). Never circular:
        only an item BEFORE `iid` can block it."""
        gid = self._gid(iid)
        if gid not in self._conv:
            return None
        for prev in reversed(self._conv[:self._conv.index(gid)]):
            if prev in skip:
                continue
            owner = self._memory_deleting.get(prev) or self._dead.get(prev)
            if owner is not None and owner != own_key and owner in self._memory_ops:
                return owner
            if self._anchorable(prev, skip):
                return None
        return None

    def _busy(self, except_rid: Optional[str] = None) -> bool:
        """Whether a reply other than `except_rid` is open on the gateway, or
        one this session asked for has not been named yet: an operation's
        frames wait for it to end (by choice: see the ordering note above). A reply open for
        longer than _OPEN_REPLY_MAX_S is taken to have ended without a done."""
        now = time.time()
        for rid, at in list(self._open_replies.items()):
            if now - at > _OPEN_REPLY_MAX_S:
                del self._open_replies[rid]
            elif rid != except_rid:
                return True
        return bool(self._reply_start_at) and now - self._reply_start_at < 2.0

    def _op_ready(self, op: dict) -> bool:
        """Whether an operation's frames may go out now (rule 1 and the busy rule),
        and if not, what it waits for (`waiting_for`, read on expiry)."""
        if op.get("kind") == "reply":
            rid = op.get("response_id")
            if rid not in self._reply_done_seen:
                op["waiting_for"] = "done"
                return False
            if self._busy(except_rid=rid):
                op["waiting_for"] = "idle"
                return False
            return True
        target = self._gid(op.get("item_id"))
        if (self._item_info.get(target) or {}).get("unconfirmed"):
            op["waiting_for"] = "item"
            return False
        if self._busy():
            op["waiting_for"] = "idle"
            return False
        return True

    async def _kick_ops(self) -> None:
        """Start every pending operation that may go now, and complete one
        whose insert waited on an operation that has since gone. From the
        task iterating events(), at a done, an item added, or a quiet poll."""
        for key, op in list(self._memory_ops.items()):
            if op.get("state") == "pending" and self._op_ready(op):
                op["deferred"] = True
                await self._start_memory_op(key)
            elif op.get("unblocked"):
                op["unblocked"] = False
                await self._complete_memory_op(key)

    def _settle_idle(self) -> None:
        if not self._memory_ops:
            self._memory_idle.set()

    def _known_reply(self, rid: str) -> bool:
        # _created_ids is pruned at the done, hence the other sets.
        return bool(rid) and (
            rid in self._reply_items or rid in self._reply_done_seen
            or rid in self._created_ids or rid == self._response_created_id
            or rid in self._memory_ops or rid in self._done_ids)

    def reply_item_ids(self, rid: str) -> list:
        return list(self._reply_items.get(rid, [])) if self.track_items else []

    def reply_done_seen(self, rid: str) -> bool:
        return bool(self.track_items and rid in self._reply_done_seen)

    def memory_done(self, rid: str) -> Optional[str]:
        """What was done to reply `rid`'s items, if anything: "running",
        "replaced", "deleted", "refused", "no_items" or "expired"."""
        return self._memory_done.get(rid) if self.track_items else None

    def reserve_memory(self, rid: Optional[str], *,
                       context: Optional[dict] = None) -> bool:
        """Hold reply-starts on this session for reply `rid` before what is
        to be done with it is known. The runner reserves at the barge-in
        itself, synchronously, because the floor can come back before the
        turn's finalize decides: the cancelled reply's stale response_done
        releases it (_pump_member's barged_in branch) while the finalize is
        still waiting for the transcript. forget_reply fills the reservation
        in; release_memory drops it when the line is to be kept whole."""
        if not (self.track_items and rid) or rid in self._memory_done:
            return False
        if rid not in self._memory_ops:
            self._memory_ops[rid] = {
                "key": rid, "kind": "reply", "response_id": rid,
                "state": "reserved", "requested_at": time.time(),
                "deferred": False, "context": dict(context or {})}
            self._memory_idle.clear()
        return True

    def release_memory(self, rid: Optional[str]) -> bool:
        op = self._memory_ops.get(rid) if rid else None
        if op is None or op.get("state") != "reserved":
            return False
        del self._memory_ops[rid]
        self._settle_idle()
        return True

    def cancel_memory_op(self, rid: Optional[str]) -> bool:
        """Withdraw an operation on `rid` that has not begun sending: the
        reply it would delete has begun to play after all (a stale hold the
        pump spliced in when the floor reached it)."""
        op = self._memory_ops.get(rid) if rid else None
        if op is None or op.get("state") == "running":
            return False
        del self._memory_ops[rid]
        self._settle_idle()
        return True

    async def forget_reply(self, rid: Optional[str], *,
                           keep_text: Optional[str] = None,
                           context: Optional[dict] = None) -> str:
        """Delete every message item of reply `rid` and put `keep_text` back
        in its place (only delete when it is empty). "untracked" on a
        session that does not track; "unknown" for a reply this socket never
        named; "already" when it was done or is being done; "closed" when
        the socket is gone; "sent" when the reply's done had been seen and no
        other reply is open, and the deletes have gone out from the caller's
        task, before anything else the caller sends; "deferred" when they
        will go out from events() once both hold. `context` is the runner's,
        echoed on the outcome events."""
        if not self.track_items:
            return "untracked"
        if not rid or not self._known_reply(rid):
            return "unknown"
        op = self._memory_ops.get(rid)
        if rid in self._memory_done or (op or {}).get("state") == "running":
            return "already"
        if self.ws is None:
            return "closed"
        if op is None:
            op = {"key": rid, "kind": "reply", "response_id": rid,
                  "requested_at": time.time(), "deferred": False,
                  "context": {}}
        op.update(state="pending", keep_text=self._kept_words(keep_text),
                  insert_role="assistant",
                  context={**(op.get("context") or {}), **dict(context or {})})
        self._memory_ops[rid] = op
        self._memory_idle.clear()
        if self._op_ready(op):
            await self._start_memory_op(rid)
            return "sent"
        return "deferred"

    def _kept_words(self, text: Optional[str]) -> Optional[str]:
        """The heard words a reply's items are replaced by, as this session
        keeps them. On the cascade route (11-16b, #297) without playback_cut's
        trailing "\u2026": they become an assistant message of Argon's own
        history, and a model shown its earlier turns ending in "\u2026" may
        take to ending its lines that way. The record keeps the "\u2026".

        And, since 2026-11-28a, ended at their last clause (close_cut_line):
        a message of its own that stops mid-clause is one Argon finishes. S3A
        sims 2026-11-28: Casey, cut at "...and there is more of it than",
        answered "What do you need from me this week?" with "I can carry. It
        all goes out under my name now", with or without a note telling her
        not to. The record keeps every heard word."""
        text = (text or "").strip()
        if text and family_of(self.model or "") == "cascade":
            cut = text.endswith("\u2026")
            text = text.rstrip("\u2026").rstrip()
            if cut:
                text = close_cut_line(text)
        return text or None

    async def correct_item(self, item_id: Optional[str], *, role: str,
                           text: Optional[str],
                           context: Optional[dict] = None) -> str:
        """Replace one item (a told note, by the name inject_text was given)
        by `text` in place, or delete it when `text` is empty. Same states as
        forget_reply: "deferred" while the gateway has not yet said under
        which id it keeps the note, or while a reply is open here."""
        if not self.track_items:
            return "untracked"
        if not item_id or (item_id not in self._item_info
                           and self._gid(item_id) not in self._item_info):
            return "unknown"
        if self.ws is None:
            return "closed"
        key = f"told:{item_id}"
        if key in self._memory_ops:
            return "already"
        ctx = dict(context or {})
        op = self._memory_ops[key] = {
            "key": key, "kind": "told_correction", "item_id": item_id,
            "response_id": ctx.get("response_id"), "state": "pending",
            "keep_text": (text or "").strip() or None, "insert_role": role,
            "requested_at": time.time(), "deferred": False, "context": ctx}
        self._memory_idle.clear()
        if self._op_ready(op):
            await self._start_memory_op(key)
            return "sent"
        return "deferred"

    async def _start_memory_op(self, key: str) -> None:
        """Send an operation's deletes. Marked running first, so a second
        request cannot start it twice and the gate keeps holding reply-starts
        through the awaits below; and EVERY item is marked as awaited before
        the first frame goes out, so an ack read while a later delete is
        still being sent (a socket whose send yields) can never complete the
        operation early."""
        op = self._memory_ops.get(key)
        if op is None or op.get("state") == "running":
            return
        op["state"] = "running"
        op["started_at"] = time.time()
        if op["kind"] == "reply":
            rid = op["response_id"]
            self._memory_done[rid] = "running"
            self._bound(self._memory_done, 256)
            items = [self._gid(i) for i in self._reply_items.get(rid, [])]
            msgs = [i for i in items
                    if (self._item_info.get(i) or {}).get("type", "message") == "message"]
            kept = [i for i in items if i not in msgs]
        else:
            op["item_id"] = self._gid(op["item_id"])
            msgs, kept = [op["item_id"]], []
        op["items_deleted"], op["items_kept"] = msgs, kept
        op["deleted_text"] = " ".join(
            t for t in ((self._item_info.get(i) or {}).get("text") for i in msgs) if t)
        op["awaiting"], op["failed"] = set(msgs), []
        for iid in msgs:
            self._memory_deleting[iid] = key
        for iid in msgs:
            eid = await self._send_memory(
                {"type": "conversation.item.delete", "item_id": iid},
                op="delete", item_id=iid, key=key,
                response_id=op.get("response_id"), context=op["context"])
            if eid is None:
                op["awaiting"].discard(iid)
                self._memory_deleting.pop(iid, None)
                op["failed"].append(iid)
        if not op["awaiting"]:
            await self._complete_memory_op(key)

    async def _on_item_deleted(self, iid: Optional[str]) -> None:
        key = self._memory_deleting.pop(iid, None)
        # One ack answers one delete frame: the oldest of ours still awaited
        # for this item (one socket, frames answered in the order they were
        # sent; the ack carries no event_id of ours). Any later delete frame
        # still out for it stays awaited until its own answer, which, an
        # error under its event_id, is then handled as that frame's (review
        # of 2026-10-01: every one was dropped here, and a resend's refusal
        # then reached the bridge's general error path and ended the reply
        # streaming on that member).
        for eid, f in list(self._memory_frames.items()):
            if f.get("op") == "delete" and f.get("item_id") == iid:
                self._answered(eid)
                break
        op = self._memory_ops.get(key) if key else None
        if op is None:
            return
        op["awaiting"].discard(iid)
        if not op["awaiting"]:
            await self._complete_memory_op(key)

    async def _complete_memory_op(self, key: str) -> None:
        """Every delete answered: put the heard words back and say what was
        done. The anchor is read now, not when the deletes went out: the
        deleted items have kept their place in the mirror until this moment
        (_dead), so an item inserted or deleted beside them meanwhile is
        allowed for. The words go back when the line's first item is gone,
        even if a later one survived a second refusal (`partial`): kept out,
        the character would remember only the unheard tail."""
        op = self._memory_ops.get(key)
        if op is None or op.get("completed") or op.get("awaiting"):
            return
        msgs = op.get("items_deleted") or []
        failed = op.get("failed") or []
        gone = [i for i in msgs if i not in failed]
        text = op.get("keep_text")
        if text and gone and msgs[0] not in failed:
            blocker = self._anchor_blocker(msgs[0], set(msgs), key)
            if blocker is not None:
                waiting = self._after_op.setdefault(blocker, [])
                if key not in waiting:
                    waiting.append(key)
                return
        op["completed"] = True
        anchor, placement = (self._anchor(msgs[0], skip=set(msgs))
                             if msgs else (None, None))
        for iid in gone:
            self._dead.pop(iid, None)
            if iid in self._conv:
                self._conv.remove(iid)
        inserted, skipped = None, None
        if text and msgs:
            if not gone:
                skipped = "delete_refused"
            elif msgs[0] in failed:
                skipped = "first_item_kept"
            else:
                inserted = await self.insert_item(
                    op.get("insert_role") or "assistant", text,
                    previous_item_id=anchor, key=key,
                    response_id=op.get("response_id"), context=op["context"])
                if inserted is None:
                    skipped = "send_failed"
        if not msgs:
            action = "no_items"
        elif not gone:
            action = "refused"
        elif inserted:
            action = "replaced" if op["kind"] == "reply" else "corrected"
        else:
            action = "deleted"
        if op["kind"] == "reply":
            self._memory_done[op["response_id"]] = action
        now = time.time()
        self._memory_outbox.append({
            "type": "memory_op", "kind": op["kind"],
            "response_id": op.get("response_id"), "action": action,
            "items_deleted": gone, "items_refused": list(failed),
            "items_kept": op.get("items_kept") or [],
            "partial": bool(gone and failed),
            "deleted_text": op.get("deleted_text") or "",
            "inserted_item_id": inserted,
            "inserted_text": text if inserted else None,
            "insert_skipped": skipped,
            "previous_item_id": anchor if inserted else None,
            "placement": placement if inserted else None,
            "deferred": bool(op.get("deferred")),
            "waited_s": round(now - op.get("requested_at", now), 3),
            "context": op.get("context") or {}})
        # Released only now, after the replacement's frame has gone out: a
        # reply-start waiting on the gate follows the words put back.
        self._memory_ops.pop(key, None)
        for later in self._after_op.pop(key, []):
            await self._complete_memory_op(later)
        self._settle_idle()

    def _create_frame(self, iid: str, role: str, text: str, *,
                      previous_item_id: Optional[str], named: bool) -> dict:
        part = "output_text" if role == "assistant" else "input_text"
        item = {"type": "message", "role": role,
                "content": [{"type": part, "text": text}]}
        if named:
            item = {"id": iid, **item}
        return {"type": "conversation.item.create",
                **({"previous_item_id": previous_item_id}
                   if previous_item_id else {}),
                "item": item}

    async def insert_item(self, role: str, text: str, *,
                          previous_item_id: Optional[str] = None,
                          item_id: Optional[str] = None,
                          key: Optional[str] = None,
                          response_id: Optional[str] = None,
                          context: Optional[dict] = None) -> Optional[str]:
        """Create one message item, after `previous_item_id` when given
        ("root": at the front). Sent under an id of ours unless the gateway
        has refused one on this socket (accepted and echoed, measured
        2026-10-01; _recover_memory_error still falls back to the id-less
        frame). Returns the mirror's id for it, None when nothing was sent."""
        if not self.track_items:
            return None
        named = not self._ids_refused
        iid = item_id or new_item_id("a" if role == "assistant" else role[:1])
        frame = self._create_frame(iid, role, text,
                                   previous_item_id=previous_item_id, named=named)
        self._pending_creates.append((iid, role, text))
        del self._pending_creates[:-64]
        self._optimistic_place(iid, previous_item_id, role, text, named=named)
        eid = await self._send_memory(
            frame, op="insert", item_id=iid, key=key, response_id=response_id,
            context=context, extra={"role": role, "text": text, "named": named})
        if eid is None:
            self._unplace(iid)
            return None
        return iid

    async def seed_item(self, role: str, text: str) -> Optional[str]:
        """One message item of a REBUILT room member's conversation (pipeline
        2026-10-14a): a participant line or a colleague's told note as a user
        item, one of the character's own lines as an assistant output_text
        item, at the end of the conversation, asking for nothing. On a session
        that tracks its items it is insert_item's frame (an id of ours, an
        event_id, so a refusal is a memory_op_error with the measured
        fallbacks, and the mirror knows the item); on one that does not (a
        room at 30a's knobs) it is the same create with neither. Returns the
        mirror's id, "" for an untracked frame that went out, None when
        nothing was sent."""
        if self.track_items:
            if role == "assistant":
                # Its own heard words, as forget_reply would have kept them.
                text = self._kept_words(text) or text
            return await self.insert_item(role, text, context={"kind": "seed"})
        if self.ws is None:
            return None
        failures = self.send_failures
        await self._send(self._create_frame("", role, text,
                                            previous_item_id=None, named=False))
        if self.ws is None or self.send_failures > failures:
            return None
        return ""

    def adopt_seeded_reply(self, rid: Optional[str], item_id: Optional[str]) -> bool:
        """Let a seeded item stand for reply `rid` of the conversation this
        session replaced (pipeline 2026-10-14a): the character's own line, put
        back as one item when the member was rebuilt. A cut that lands on that
        line afterwards (it was still playing on the page) then finds it by
        the reply's name, exactly as on the old session, and forget_reply
        deletes the item and puts the heard words in its place. The reply is
        long over, so its done counts as seen. Only on a tracking session."""
        if not (self.track_items and rid and item_id):
            return False
        self._reply_items[rid] = [item_id]
        self._bound(self._reply_items, 256)
        self._reply_done_seen[rid] = time.time()
        self._bound(self._reply_done_seen, 256)
        self._info(item_id)["rid"] = rid
        return True

    async def _send_memory(self, frame: dict, *, op: str, item_id: Optional[str],
                           key: Optional[str] = None,
                           response_id: Optional[str] = None,
                           context: Optional[dict] = None,
                           extra: Optional[dict] = None) -> Optional[str]:
        """Send one memory frame under an event_id of ours, registered so an
        error answering it can be told from an error of a reply. None when
        it did not leave: the socket was gone (which _send would have
        swallowed without counting) or the send failed; said as a
        memory_op_error either way, so an operation never reports as done a
        frame that never went."""
        self._memory_seq += 1
        eid = f"{_MEMORY_EID}{self._memory_seq:x}"
        why = None
        if self.ws is None:
            why = ("closed", "the session's socket is gone; nothing was sent")
        else:
            self._memory_frames[eid] = {
                "op": op, "item_id": item_id, "key": key,
                "response_id": response_id, "context": dict(context or {}),
                "previous_item_id": frame.get("previous_item_id"),
                "at": time.time(), **(extra or {})}
            self._bound(self._memory_frames, 256)
            failures = self.send_failures
            await self._send({**frame, "event_id": eid})
            if self.send_failures > failures:
                self._memory_frames.pop(eid, None)
                why = ("send_failed", self.last_send_error or "send failed")
        if why is not None:
            self.memory_errors += 1
            self._memory_outbox.append({
                "type": "memory_op_error", "op": op, "item_id": item_id,
                "response_id": response_id, "code": why[0], "param": "",
                "message": why[1], "context": dict(context or {}),
                "recovery": None})
            return None
        return eid

    def _expire_memory_ops(self) -> None:
        """Give up on operations whose reply never ended, whose decision
        never came, whose told note the gateway never named, or whose deletes
        were never answered, after MEMORY_OP_TTL_S, touching nothing more.
        Rule 1 holds by construction: with no done, nothing of that reply was
        ever sent a delete."""
        if not self._memory_ops:
            return
        now = time.time()
        for key, op in list(self._memory_ops.items()):
            since = op.get("started_at") or op.get("requested_at") or now
            if now - since <= MEMORY_OP_TTL_S:
                continue
            del self._memory_ops[key]
            state = op.get("state")
            if state == "running":
                why = "no_ack"
            elif state == "reserved":
                why = "no_decision"
            else:
                why = {"idle": "busy", "item": "no_item"}.get(
                    op.get("waiting_for"), "no_done")
            for iid in list(op.get("awaiting") or ()):
                self._memory_deleting.pop(iid, None)
            for iid in op.get("items_deleted") or []:
                if iid in self._dead:
                    self._dead.pop(iid, None)
                    if iid in self._conv:
                        self._conv.remove(iid)
            for later in self._after_op.pop(key, []):
                if later in self._memory_ops:
                    self._memory_ops[later]["unblocked"] = True
            rid = op.get("response_id")
            if op.get("kind") == "reply" and self._memory_done.get(rid) == "running":
                self._memory_done[rid] = "expired"
            self._memory_outbox.append({
                "type": "memory_op_skipped", "response_id": rid,
                "kind": op.get("kind"), "why": why,
                "items_sent": [i for i in (op.get("items_deleted") or [])
                               if i not in (op.get("failed") or [])],
                "context": op.get("context") or {}})
        self._settle_idle()

    async def _memory_ready(self, before: str) -> None:
        """The ordering gate (rule 2): a frame that starts a reply on this
        session is not sent while a memory operation here is still waiting
        for its reply's done, its decision, or its deletes' acks, for at most
        MEMORY_SETTLE_S. Every wait is written down: `memory_op_waited` when
        the operation finished first, `memory_op_late` when the reply-start
        went first. Never waits from inside the task iterating events() (the
        member pump's own retry), where the frame that would end the wait
        can only be read once this returns: that is recorded as late with
        own_task. Callers test `self._memory_ops` before awaiting this, so a
        session with nothing pending (every 1:1 session) never yields here.

        A room grant is gated once, by memory_settled ahead of its silence
        pad (GroupRoom.give_floor), and until memory_grant_over every later
        reply-start of that grant (its commit, the response.create of a
        commit+create grant or a commit-only grant's fallback) goes without
        waiting again. The commit is right behind that wait, which has just
        been spent; and a wait behind the commit could not succeed: the
        grant's own commit makes this member busy (_busy) for up to 2 s, and
        no operation's frames go out while it is, so it was MEMORY_SETTLE_S
        of dead air spent for nothing (review of 2026-10-01: a commit+create
        grant waited the settle time twice). An operation that wait did not
        write down (decided after it) is written down here as late, with
        nothing waited. Only the grant's own task goes ungated: give_floor
        sends every frame of a grant itself, and a reply-start from anywhere
        else in that window (a commit-only grant's lasts up to
        ROOM_GRANT_UNANSWERED_S) is not the grant's and is gated as usual."""
        self._expire_memory_ops()
        if not self._memory_ops:
            return
        if (self._grant_task is not None
                and asyncio.current_task() is self._grant_task):
            fresh = [k for k in self._memory_ops if k not in self._grant_reported]
            if fresh:
                self._grant_reported.update(fresh)
                self.memory_late += 1
                self._memory_outbox.append({
                    "type": "memory_op_late", "before": before,
                    "pending": [self._memory_ops[k].get("response_id") or k
                                for k in fresh],
                    "waited_s": 0.0,
                    "own_task": asyncio.current_task() is self._events_task})
            return
        t0 = time.time()
        own = asyncio.current_task() is self._events_task
        if self._events_running and not own and MEMORY_SETTLE_S > 0:
            try:
                await asyncio.wait_for(self._memory_idle.wait(), MEMORY_SETTLE_S)
            except asyncio.TimeoutError:
                pass
            if not self._memory_ops:
                self._memory_outbox.append({
                    "type": "memory_op_waited", "before": before,
                    "waited_s": round(time.time() - t0, 3)})
                return
        self.memory_late += 1
        self._memory_outbox.append({
            "type": "memory_op_late", "before": before,
            "pending": [op.get("response_id") or k
                        for k, op in self._memory_ops.items()],
            "waited_s": round(time.time() - t0, 3), "own_task": own})

    async def memory_settled(self, before: str = "grant") -> None:
        """The ordering gate for a whole grant, ahead of its silence pad
        (GroupRoom.give_floor): the wait is done before the pad goes into
        the input buffer rather than between the pad and the commit, so what
        the participant says during it is not committed behind the pad. No
        reply-start of the grant waits again until memory_grant_over, which
        give_floor calls after its last frame (see _memory_ready), so one
        grant waits MEMORY_SETTLE_S at most, on every branch of it."""
        if not self.track_items:
            return
        self._grant_task = None
        if self._memory_ops:
            await self._memory_ready(before)
        # Whatever is still pending was written down by that wait, as late.
        self._grant_reported = set(self._memory_ops)
        self._grant_task = asyncio.current_task()

    def memory_grant_over(self) -> None:
        """give_floor's last frame has gone: the next reply-start on this
        member is gated as any other is (_memory_ready)."""
        self._grant_task = None
        self._grant_reported = set()

    def _memory_error_owner(self, ev: dict, err: dict) -> Optional[dict]:
        """The memory frame an `error` answers, taken once; None for any
        other error, which then takes the bridge's usual path unchanged.

        By our event_id, and by nothing else: the gateway echoes it
        (measured 2026-10-01: a refused delete came back as
        item_delete_invalid_item_id and a refused anchored create as
        item_create_invalid_previous_item_id, both with our event_id), and
        no other frame of ours sends one (_MEMORY_EID). An error under one
        whose frame has already had its answer (acked, or refused before) is
        still ours: it is returned `answered`, with that frame's record while
        _memory_answered still holds it, and nothing more is done about it.
        Never the general path: there it would end the reply streaming on
        this member as interrupted and reach the page."""
        eid = str(err.get("event_id") or ev.get("event_id") or "")
        if not eid.startswith(_MEMORY_EID):
            return None
        owner = self._answered(eid)
        if owner is not None:
            return owner
        return {**(self._memory_answered.get(eid) or {}), "answered": True}

    async def _recover_memory_error(self, owner: dict, param: str = "") -> dict:
        """What is done about a refused memory frame.

        A refused delete is sent once more (a refusal can be transient, and
        the operation's whole point is lost if a reply's first item stays);
        refused again, it leaves its item in place, and its operation goes
        on without it (_complete_memory_op).

        A refused insert falls back, one step at a time, to the frame that
        was measured: first the same create without an id of ours (the
        gateway's own id is then learned from its
        conversation.item.added, and no later insert on this socket names
        one), then, if it was anchored, at the end of the conversation (its
        anchor may have gone under it; anchors on an audio item and "root" both
        worked, measured 2026-10-01). Each resend is
        a memory frame too, so a second refusal is recognised again; the
        chain ends with an id-less create at the end."""
        op, iid = owner.get("op"), owner.get("item_id")
        if op == "delete":
            key = owner.get("key") or self._memory_deleting.get(iid)
            mop = self._memory_ops.get(key) if key else None
            if (mop is not None and not owner.get("retry")
                    and iid in (mop.get("awaiting") or ())):
                eid = await self._send_memory(
                    {"type": "conversation.item.delete", "item_id": iid},
                    op="delete", item_id=iid, key=key,
                    response_id=owner.get("response_id"),
                    context=owner.get("context"), extra={"retry": True})
                if eid is not None:
                    return {"recovery": "delete_resent"}
            self._memory_deleting.pop(iid, None)
            if mop is not None and iid in (mop.get("awaiting") or ()):
                mop["awaiting"].discard(iid)
                mop["failed"].append(iid)
                if not mop["awaiting"]:
                    await self._complete_memory_op(key)
            return {}
        if op == "insert":
            self._unplace(iid)
            role, text = owner.get("role") or "assistant", owner.get("text") or ""
            anchor = owner.get("previous_item_id")
            named = bool(owner.get("named"))
            if named and param != "previous_item_id":
                # Our id, refused (or an unknown reason): the measured frame,
                # with the same anchor and no id.
                self._ids_refused = True
                nxt, recovery, placement = anchor, "inserted_without_id", (
                    "in_place" if anchor else "end")
            elif anchor:
                nxt, recovery, placement = None, "inserted_at_end", "end_after_error"
            else:
                return {}
            new = new_item_id("a" if role == "assistant" else role[:1])
            self._pending_creates.append((new, role, text))
            del self._pending_creates[:-64]
            self._optimistic_place(new, nxt, role, text, named=False)
            eid = await self._send_memory(
                self._create_frame(new, role, text, previous_item_id=nxt,
                                   named=False),
                op="insert", item_id=new, key=owner.get("key"),
                response_id=owner.get("response_id"),
                context=owner.get("context"),
                extra={"role": role, "text": text, "named": False})
            if eid is None:
                self._unplace(new)
                return {}
            return {"recovery": recovery, "retry_item_id": new,
                    "placement": placement}
        return {}

    @property
    def owns_input_buffer(self) -> bool:
        """True where the gateway buffer holds exactly what this bridge
        appended and only this bridge's commit closes it: the families whose
        row switches the gateway's own turn detection off. Only there can a
        clear be sent without cutting into a turn the gateway is segmenting,
        and only there can a transcript be matched to the commit that made
        it."""
        caps = capabilities_for(self.model)
        return bool(caps and caps.needs_turn_detection_null)

    @property
    def discards_cancelled_output(self) -> bool:
        """See cancelled_output_discard. Read per call, like the knob."""
        return discards_cancelled_output(self.model)

    def _reset_items(self) -> None:
        self._item_rid = None
        self._item_lines = {}
        self._delta_item = None

    def _item_line(self, rid: Optional[str], item: Optional[str], text: str) -> str:
        """The whole reply's line once `item`'s transcript is `text`.

        Keyed by the reply's name, not reset at response.done, because an
        item's transcript.done can trail its reply's done. Without both a
        reply name and an item name there is nothing to join on, and the line
        is the item's own, as it always was."""
        if not (rid and item):
            return text
        if rid != self._item_rid:
            self._item_rid = rid
            self._item_lines = {}
        self._item_lines[item] = text
        return " ".join(t for t in self._item_lines.values() if t)

    def _discard_frame(self, rid: str, etype: str, ev: dict) -> Optional[dict]:
        """Account for one frame of a cancelled reply that is not relayed.

        Returns a cancelled_output event to hand on at once for a frame that
        trails the reply's own response.done (the summary for that reply has
        already gone); None otherwise."""
        entry = self._discard_ids.get(rid)
        late = entry is None
        if late:
            entry = {"audio_bytes": 0, "audio_deltas": 0, "text": "",
                     "transcripts": [], "frames": 0}
        entry["frames"] += 1
        if etype in ("response.output_audio.delta", "response.audio.delta"):
            try:
                entry["audio_bytes"] += len(base64.b64decode(ev.get("delta") or ""))
            except (binascii.Error, ValueError):
                pass
            entry["audio_deltas"] += 1
        elif etype in ("response.output_audio_transcript.delta",
                       "response.audio_transcript.delta"):
            entry["text"] += ev.get("delta") or ""
        elif etype in ("response.output_audio_transcript.done",
                       "response.audio_transcript.done"):
            if ev.get("transcript"):
                entry["transcripts"].append(ev["transcript"])
        if late:
            if not (entry["audio_bytes"] or entry["text"] or entry["transcripts"]):
                return None
            return self._cancelled_output(rid, entry, late=True)
        return None

    def _discarding(self, rid: Optional[str]) -> bool:
        return bool(rid) and (rid in self._discard_ids
                              or rid in self._discarded_done)

    def _close_discard(self, rid: str) -> Optional[dict]:
        """Stop collecting for `rid` and return what was dropped (None if it
        was not being collected). Its name is kept, bounded, so a frame that
        trails it is still dropped."""
        entry = self._discard_ids.pop(rid, None)
        self._discarded_done[rid] = True
        while len(self._discarded_done) > 64:
            self._discarded_done.pop(next(iter(self._discarded_done)))
        return entry

    @staticmethod
    def _cancelled_output(rid: str, entry: dict, *, late: bool = False) -> dict:
        return {"type": "cancelled_output", "response_id": rid,
                # Gateway audio is 24 kHz PCM16: 48 bytes per ms.
                "audio_ms": entry["audio_bytes"] // (GATEWAY_OUTPUT_RATE * 2 // 1000),
                "audio_deltas": entry["audio_deltas"], "text": entry["text"],
                "transcripts": list(entry["transcripts"]),
                "frames": entry["frames"], "late": late,
                # Cancelled a second time once named (cancel_unheard_reply).
                **({"recancelled": True} if entry.get("recancelled") else {})}

    def _tag_commit(self, *, probe: bool = False, replay: bool = False) -> None:
        """Note a commit about to be sent, and start the next one's count."""
        self.commits += 1
        voiced, span = self._voiced_ms, self._voiced_span_ms()
        # Read before the reset below: how much of the buffer follows its
        # first voiced frame (see spoken_at).
        after_first = (self._appended_ms - self._voiced_first_ms
                       if self._voiced_first_ms is not None else None)
        previous = self._last_commit_at
        audio = bytes(self._commit_audio)
        self._reset_voice_count()
        self._last_commit_at = time.time()
        if not self.owns_input_buffer:
            return
        counted = self.voiced_bar is not None
        try:
            began = self.speech_began() if self.speech_began is not None else None
        except Exception:  # noqa: BLE001 - a date is never worth a commit
            began = None
        if not isinstance(began, float) or began <= previous:
            # No speech the VAD confirmed since the last commit: the first
            # voiced frame, counted back from now on the buffer's own audio
            # (the page streams without gaps; the worklet sends zeros while
            # muted), which also dates a restart's pre-roll where it was said
            # rather than when it was re-sent.
            began = (self._last_commit_at - after_first / 1000.0
                     if counted and after_first is not None else None)
        tag = {
            "voiced_ms": int(round(voiced)) if counted else None,
            "voiced_span_ms": int(round(span)) if counted else None,
            "probe": probe, "replay": replay,
            "committed_at": self._last_commit_at,
            # When the participant began saying what this commit holds (wall
            # clock; issue #50): the runner VAD's speech_started for the turn
            # this commit closes. Its transcript can land after a character's
            # line has begun, and the record and the page order the line by
            # this instead. Not the buffer's first voiced frame where the VAD
            # has one: a buffer can open on voice from before a reply the
            # participant then sat through (S2A 09bcbb at 60-89 s: voice 0.4 s
            # after one commit, then Morgan's 14 s reply, then their next
            # line, committed as one 27.7 s span). None where nothing in it
            # was voiced.
            "spoken_at": began,
            # What this commit held (see _commit_audio), for the speech
            # check. Only the newest few tags keep theirs: a tag no
            # transcript came for is not worth 20 s of audio.
            "pcm": audio,
        }
        self._commit_tags.append(tag)
        # A gateway that never answers a commit must not grow this forever.
        del self._commit_tags[:-16]
        for old in self._commit_tags[:-COMMIT_AUDIO_TAGS]:
            old.pop("pcm", None)
            # A check started for it finishes on its own (it is bounded);
            # nothing will read it.
            old.pop("check", None)
        if self.on_commit is not None and not probe and audio:
            try:
                self.on_commit(tag)
            except Exception:  # noqa: BLE001 - never cost the participant a commit
                pass

    def _reset_voice_count(self) -> None:
        """A new buffer: nothing appended to it, nothing voiced in it."""
        self._voiced_ms = 0.0
        self._appended_ms = 0.0
        self._voiced_first_ms = self._voiced_last_ms = None
        self._commit_audio = bytearray()

    def _voiced_span_ms(self) -> float:
        """First voiced frame's start to last voiced frame's end, since the
        last commit or clear; 0 with no voiced frame at all."""
        if self._voiced_first_ms is None or self._voiced_last_ms is None:
            return 0.0
        return self._voiced_last_ms - self._voiced_first_ms

    @property
    def last_commit_at(self) -> float:
        """When this bridge's latest commit (a turn, a probe or a replay)
        went out; 0.0 before the first. What _withdraw_reply compares a
        suppressed transcript's own committed_at against."""
        return self._last_commit_at

    def _tag_for(self, item_id: Optional[str]) -> Optional[dict]:
        """The tag of the commit this transcript came from, taken once."""
        if item_id and item_id in self._item_tags:
            return self._item_tags.pop(item_id)
        if not self._saw_committed and self._commit_tags:
            # A socket that never says input_audio_buffer.committed (a fake,
            # or a gateway that drops it): transcripts come back in commit
            # order, so the oldest unanswered commit is this one.
            return self._commit_tags.pop(0)
        return None

    def awaiting_transcript(self, within_s: float) -> bool:
        """Has a participant commit made in the last `within_s` seconds not had
        its transcript yet? What lets a room wait for every utterance that is
        already on its way before it routes (see _run_group_turn)."""
        cutoff = time.time() - within_s
        pending = list(self._commit_tags) + list(self._item_tags.values())
        return any(t["committed_at"] >= cutoff and not t["probe"]
                   for t in pending)

    def input_restart_due(self) -> bool:
        """True from a commit (or a fresh socket) until the next
        restart_input: the participant's FIRST speech_started after a commit
        may clear the buffer; any later one in the same span may not, because
        what is uncommitted then is their own speech (a turn whose commit
        returned early, a turn end withdrawn)."""
        return self.owns_input_buffer and self.commits > self._restart_mark

    def uncommitted(self) -> dict:
        """What the gateway buffer holds right now, for the record."""
        return {
            "buffer_ms": int(round(self.pending_input / 2 / self.input_rate * 1000))
            if self.input_rate else 0,
            "buffer_voiced_ms": int(round(self._voiced_ms)),
        }

    async def clear_input(self) -> dict:
        """input_audio_buffer.clear, and the books that describe the buffer.
        Returns what was discarded (audio time on the wire, and how much of
        it was voiced), so the caller can write it down."""
        gone = self.uncommitted()
        await self._send({"type": "input_audio_buffer.clear"})
        self.pending_input = 0
        self._reset_voice_count()
        # The next append is not contiguous with the last one.
        self._in_resample_state = None
        return gone

    async def restart_input(self, preroll: bytes) -> dict:
        """Start the participant's new turn on a clean buffer (issue #21).

        Nothing used to clear the gateway's input buffer between commits, and
        the page streams continuously, so a participant turn was committed
        with everything the microphone sent since the last one: up to 44 s,
        nearly all of it room tone, which the transcriber fills with stock
        phrases. Cleared here on the participant's first speech_started after
        a commit, and `preroll` (the audio from just before the mark) re-sent
        so the onset the VAD needed min_speech_ms to confirm is kept. The
        discarded audio is still in user_audio.wav; only the gateway's copy
        goes."""
        self._restart_mark = self.commits
        gone = await self.clear_input()
        step = CLIENT_RATE * 2 // 10
        for i in range(0, len(preroll), step):
            await self.send_audio(preroll[i:i + step])
        # The pre-roll was in the buffer too, so what was really thrown away
        # is the difference; said as such, not as the whole buffer.
        now = self.uncommitted()
        gone["resent_ms"] = now["buffer_ms"]
        gone["resent_voiced_ms"] = now["buffer_voiced_ms"]
        return gone

    def voiced_since_commit(self) -> Optional[int]:
        """Voiced audio appended since the last commit or clear, in ms, or
        None where this session cannot say: no voiced_bar (a room member, a
        harness), or a buffer the gateway's own turn detection commits, where
        the count is not tied to any commit of ours."""
        if self.voiced_bar is None or not self.owns_input_buffer:
            return None
        return int(round(self._voiced_ms))

    async def discard_input(self) -> dict:
        """Throw the participant's uncommitted turn away instead of committing
        it (the pre-commit voice floor, PARTICIPANT_COMMIT_MIN_VOICED_MS).

        The buffer is cleared exactly as restart_input clears it, and the
        restart is re-armed: nothing was committed, so without that the next
        speech_started would find input_restart_due False and the next turn
        would be committed with everything the microphone sent since this
        one. Returns what was discarded (see clear_input); the audio itself
        is still in user_audio.wav."""
        gone = await self.clear_input()
        self._restart_mark = self.commits - 1
        return gone

    async def cancel_unheard_reply(self) -> Optional[str]:
        """Cancel the reply in flight before any of it has been played, and
        drop whatever the gateway still sends for it (pipeline 2026-09-24a).

        On gpt, the commit itself starts a reply; the transcript arrived
        0.6-1.6 s later in the P5 sims, usually before audio (1.9-24.8 s).
        Cascade commit_turn explicitly sends response.create. Its adapter
        emits response.created at the reply task's first step, and the
        unnamed window ends when events() reads that frame. The adapter
        joins a cancelled task before accepting the next create.

        The reply can still be unnamed on either route. Frames stay ordered,
        so the next created names this reply for discard (see cancel_response).
        Callers must check that it is still unheard and belongs to this
        commit. Active only when this family's discard switch is on; returns
        the reply id, "" before it is named, or None when disabled.
        """
        if not self.discards_cancelled_output:
            return None
        rid = self._response_created_id
        await self.cancel_response()
        if not rid:
            self._discard_next_created = True
            # The cancel just sent may reach the gateway before the reply
            # exists, which it answers with response_cancel_not_active; the
            # reply would then generate in full into the gateway's
            # conversation, however much of it we drop. events() cancels it
            # again once it is named, and only then (see _recancel_on_created).
            self._unnamed_cancel = True
            self._recancel_on_created = False
        return rid or ""

    def _commit_blocked(self) -> bool:
        """commit_turn's two early returns, as a question."""
        if self._response_active and not self._response_stalled():
            return True
        return bool(self.autofire_active
                    and time.time() - self._last_output_at < 15)

    async def commit_probe(self, pad: bytes) -> Optional[dict]:
        """A silence probe's pad-and-commit, which must not become a turn.

        The watchdog's handoff and beat probes appended a pad and committed
        the whole buffer: 12+ s of the participant saying nothing, which the
        transcriber answered with "Thank you very much.", recorded as the
        participant's turn and then rated by steering (S2A, 2026-09-23). The
        buffer is cleared first and the commit tagged as a probe, so events()
        can mark its transcript and the runner can keep it out of the record.

        Not cleared when the buffer holds more voiced audio than
        drop_voiced_ms: that is a participant turn whose commit returned early
        (a reply was in flight), and its words would be lost. It is then
        committed as the participant's turn, untagged, and gated like one.
        None when commit_turn would not commit at all; otherwise what was done.
        """
        if self._commit_blocked():
            return None
        clear = self.owns_input_buffer and self._voiced_ms <= max(0, drop_voiced_ms())
        info = {"cleared": clear, **self.uncommitted()}
        if clear:
            await self.clear_input()
        await self.send_audio(pad)
        await self.commit_turn(probe=clear)
        return info

    async def commit_input(self, *, probe: bool = False) -> None:
        """Close the participant's turn without asking for a reply. Group rooms
        need this separately: one commit, then a reply per speaker."""
        if self._memory_ops:
            # On gpt the commit itself starts the reply: see _memory_ready.
            await self._memory_ready("commit")
        self._tag_commit(probe=probe)
        self.pending_input = 0
        # A commit is a new participant turn: the retry budget starts over and
        # a barge-in on the previous reply no longer describes the next one.
        # This is the ONLY place the budget is reset - not on a reply the
        # gateway starts by itself, because on this gateway that is what the
        # retry's own answer looks like once the phantom done has been read as
        # a boundary (see _response_created_id), and a budget reset there is a
        # loop.
        self._retries_this_turn = 0
        self._cancelled_by_us = False
        # A reply to THIS turn is not the one a barge-in cut off.
        self._discard_next_created = False
        self._unnamed_cancel = self._recancel_on_created = False
        self._drop_deferred("new_turn")
        with trace_context(self, "silence_probe" if probe else "participant_commit"):
            await self._send({"type": "input_audio_buffer.commit"})

    @property
    def responding(self) -> bool:
        """True while a reply is in flight. A group sequencer must wait for this
        to clear before handing the floor to the next character, the gateway
        rejects a second response.create with
        conversation_already_has_active_response.

        Reports the raw flag, including one that has gone stale, because a
        caller waiting on a reply should still see it and time out on its own
        terms; it is commit_turn/request_response that refuse to be blocked by
        a flag older than any reply (see _response_stalled)."""
        return self._response_active

    def _end_response(self) -> None:
        """Drop every trace of an in-flight reply.

        One clearing path for all four flags, called from each way a response
        can end — done, error, cancel, timeout, or the socket going away. They
        went out of sync once (a cancelled reply left autofire_active latched
        and deadlocked the encounter, see cancel_response), and each new piece
        of state here is another chance to do it again, so there is exactly one
        place that puts them all down."""
        self._response_active = False
        self.autofire_active = False
        self._response_started_at = 0.0
        self._response_saw_output = False
        self._response_audio_seen = False
        self._response_audio_closed = False
        self._response_text = ""
        self._response_audio_bytes = 0
        self._response_output_items = 0
        self._response_called = False
        self._retry_in_flight = False
        self._replay_in_flight = False
        self._audio_absent_hold = 0.0
        self._response_created_id = None
        self._requested = False
        self._request_hold_s = 0.0

    def _request_unanswered(self) -> bool:
        """True when a reply this bridge asked for has drawn nothing at all —
        not a response.created, not a delta — for REQUEST_UNANSWERED_S.

        Only for requests, never for the gateway's own replies (those have
        output by definition), and never for a retry (that is
        _retry_unanswered's case, on the tighter audio bar). Held while the
        participant is talking, like the other clocks: Gemini withholds a
        reply while it hears speech."""
        if not (self._response_active and self._requested
                and not self._response_saw_output
                and not self._retry_in_flight
                and self._response_created_id is None):
            return False
        if self._participant_speaking():
            self._audio_absent_hold = time.time()
            return False
        since = max(self._response_started_at, self._audio_absent_hold)
        return since > 0.0 and (time.time() - since) > (
            REQUEST_UNANSWERED_S + self._request_hold_s)

    def _undelivered(self, shape: str, info: Optional[dict] = None) -> Optional[dict]:
        """The `reply_missing` that the reply now ending amounts to, or None.

        _request_unanswered's case after the gateway has named the reply: one
        this bridge asked for, that response.created named (which is what
        disarms _request_unanswered), and that is ending with no audio, no
        words and no function call, so there is nothing to play, show or act
        on. `shape` says how it ended: "empty_done", the gateway's own
        response.done; "absent_done", AUDIO_ABSENT_S after a frame that was
        none of those. Carried on the response_done: no turn is open behind
        such a reply, and the 1:1 runner used to drop the done unrecorded and
        never ask again (S2A 2026-09-29: four participant lines in a row
        answered by nothing, 150-237 s, with no event of any kind). `info` is
        _done_info's, so the record says what the gateway called the reply."""
        if not (self._requested and self._response_created_id
                and not self._response_audio_seen
                and not self._response_text.strip()
                and not self._response_called):
            return None
        started = self._response_started_at
        out = {"type": "reply_missing", "shape": shape,
               "waited_s": round(time.time() - started) if started else None,
               "retryable": self._retries_this_turn < AUDIO_RETRY_LIMIT}
        for key in ("response_status", "status_reason", "output_items",
                    "output_tokens"):
            if (info or {}).get(key) is not None:
                out[key] = info[key]
        return out

    # -- audio recovery --------------------------------------------------------
    def _drop_deferred(self, why: str) -> None:
        """A held truncation verdict has been overtaken - by a new participant
        turn, a barge-in, or a reply the gateway started itself. It is still
        yielded, at the next wake, so the runner closes the turn; it is just
        no longer retryable, and `why` says what overtook it."""
        if self._deferred is not None and self._deferred.get("why") is None:
            self._deferred["why"] = why

    def _deferral_verdict(self) -> Optional[dict]:
        """The response_done for a held truncation verdict, once it is
        settled; None while the quiet window is still running.

        Settled means one of: something overtook it (see _drop_deferred), the
        participant was heard during the window, or the window passed with
        nothing on the microphone and nothing from the gateway - the only
        case that is offered for retry."""
        d = self._deferred
        if d is None:
            return None
        now = time.time()
        why = d.get("why")
        if why is None:
            if self._participant_speaking():
                why = "participant_speaking"
            elif now < d["quiet_until"]:
                return None
        self._deferred = None
        ev = {"type": "response_done", "audio_unterminated": d["unterminated"],
              "retried": d["retried"], **d["verdict"], **d.get("info", {}),
              "held_s": round(now - d["since"], 2)}
        if why is not None:
            ev["retryable"] = False
            ev["not_retryable_why"] = why
        return ev

    def _done_info(self, ev: dict) -> dict:
        """What the gateway's own response.done says about how a reply ended.

        Record-only: nothing in this bridge or the runner decides anything on
        these fields. `cap_truncated` is the one issue #23 is about: the
        session's max_output_tokens (audio tokens included, ~20 per second of
        voice) ran out mid-sentence, and the gateway said so in
        status_details while every other signal read as a clean reply end —
        the audio stream is closed properly, so _truncated() does not see it,
        and it must not: re-speaking a capped line would say it twice.
        `output_items` is the number of output items the reply came in,
        from response.output where the frame carries one, else from the
        output_item.added frames counted while it streamed, else None.
        """
        resp = ev.get("response")
        resp = resp if isinstance(resp, dict) else {}
        details = resp.get("status_details")
        details = details if isinstance(details, dict) else {}
        status = resp.get("status")
        reason = details.get("reason")
        output = resp.get("output")
        # None, not 0, where neither source says anything: the Gemini routes
        # send no output items and no `output` list at all, and a 0 there
        # would read as an empty reply.
        if isinstance(output, list) and output:
            items = len(output)
        elif self._response_output_items:
            items = self._response_output_items
        else:
            items = 0 if isinstance(output, list) else None
        usage = resp.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return {
            "cap_truncated": (status == "incomplete"
                              and reason == "max_output_tokens"),
            "response_status": status,
            "status_reason": reason,
            "output_items": items,
            "output_tokens": usage.get("output_tokens"),
        }

    def _participant_speaking(self) -> bool:
        hook = self.participant_speaking
        if hook is None:
            return False
        try:
            return bool(hook())
        except Exception:  # noqa: BLE001 - a broken hook must not end the pump
            return False

    def _audio_absent_since(self) -> float:
        return max(self._response_started_at, self._last_output_at,
                   self._audio_absent_hold)

    def _absent_bar(self) -> float:
        """The seconds of nothing that call THIS reply lost, on THIS family.

        RESPONSE_STALL_S, AUDIO_ABSENT_S and REPLAY_UNANSWERED_S are all single
        globals measured on nto.gemini-live-2.5-flash, and they stayed single
        globals through the merge while the autofire wait beside them became a
        per-family column -- which is how the replay bar ended up SHORTER than
        the deployed route's own reply latency: REPLAY_UNANSWERED_S is 4.0 s and
        the native-audio row's autofire_wait is 4.5 s, so a replayed turn there
        was declared unanswered and its session rebuilt 0.5 s before the file
        next door says that route starts speaking.

        A reply cannot be lost before the family's own floor for producing one,
        so the bar is floored by that. The row's value is read directly and not
        through autofire_wait_for_model: AUTOFIRE_WAIT is an operator knob for
        the turn-taking wait and must not silently move a recovery bar with it.

        The other two bars are NOT probed on native-audio and are left where the
        measurement put them; that is recorded in the row and in
        docs/migration-plan.md rather than guessed at here.
        """
        if not self._replay_in_flight:
            return AUDIO_ABSENT_S
        caps = capabilities_for(self.model)
        return max(REPLAY_UNANSWERED_S, caps.autofire_wait if caps else 0.0)

    def _audio_watching(self) -> bool:
        """True while the AUDIO_ABSENT_S clock is running: a reply that has
        produced something (words without voice yet, or voice that has since
        gone quiet), or a retry we issued that has produced nothing yet."""
        return self._response_active and (
            self._response_saw_output or self._retry_in_flight)

    def _output_stalled(self) -> bool:
        """True when a reply's audio has arrived and then NOTHING has, for
        AUDIO_ABSENT_S - no delta and no response.done. The third shape the
        constant describes; held while the participant talks, like the other
        two."""
        if not (self._response_active and self._response_saw_output
                and self._response_audio_seen):
            return False
        if self._participant_speaking():
            self._audio_absent_hold = time.time()
            return False
        return (time.time() - self._audio_absent_since()) > AUDIO_ABSENT_S

    def _retry_unanswered(self) -> bool:
        """True when the turn's retry has produced nothing for AUDIO_ABSENT_S.

        A retry is our own request with a known answer time - 0.3 s to the
        first delta whenever the gateway answered one live - so an unanswered
        retry is not RESPONSE_STALL_S's case: leaving it to the 45 s watchdog
        measured 61 s of dead air per stall, worse than the 47 s it replaced.
        Held while the participant talks, like _audio_absent."""
        if not (self._response_active and self._retry_in_flight
                and not self._response_saw_output):
            return False
        if self._participant_speaking():
            self._audio_absent_hold = time.time()
            return False
        bar = self._absent_bar()
        return (time.time() - self._audio_absent_since()) > bar

    def _audio_absent(self) -> bool:
        """True when a reply's transcript arrived and its audio has not, for
        longer than first audio ever takes on this gateway (AUDIO_ABSENT_S),
        counted from the last sign of life and held while the participant is
        talking. See the constant for the measurement behind the bar."""
        if not (self._response_active and self._response_saw_output
                and not self._response_audio_seen):
            return False
        if self._participant_speaking():
            self._audio_absent_hold = time.time()
            return False
        return (time.time() - self._audio_absent_since()) > AUDIO_ABSENT_S

    def _audio_metrics(self) -> dict:
        ms = int(round(self._response_audio_bytes / 2 / GATEWAY_OUTPUT_RATE * 1000))
        return {"words": _word_count(self._response_text), "audio_ms": ms,
                "text": self._response_text}

    def _truncated(self, unterminated: bool) -> bool:
        """The words-per-second shortfall detector.

        Fires only for a reply whose audio stream the gateway never closed
        (`unterminated`, the defect's own signature) AND whose delivered audio
        is under half of what its own transcript needs at a spoken rate, with
        at least four words and at least a second missing - turn_audio's rule,
        so the live decision and the post-hoc scan agree on what "short" means.
        Proven not to fire on the shortest legitimate replies: a one- or
        two-word line has no ratio worth reading and is excluded by the word
        floor. The `unterminated` gate is load-bearing, not belt and braces:
        properly CLOSED replies under the half-ratio do occur live (0.35-0.49
        of expected, measured on replies a barge-in cancelled and on a head
        glued to a resumed reply), so the ratio alone would fire on them, and
        it is the gateway's own missing output_audio.done that says this one
        stopped rather than finished.

        Even then the verdict is not final here: a retryable one is HELD for
        AUDIO_RETRY_QUIET_S in events(), because the same signature is what the
        gateway produces when it interrupts a reply for speech it heard.
        """
        if not unterminated:
            return False
        return _audio_shortfall(self._response_text,
                                self._audio_metrics()["audio_ms"]) is not None

    def _retry_verdict(self, reason: Optional[str]) -> dict:
        """What the runner needs to decide on and record a retry: the reason a
        detector fired (None when neither did, or when this reply was one we
        cancelled - a barge-in is not a truncation), whether the turn's one
        retry is still available, and the reply's own numbers."""
        if reason is None or self._cancelled_by_us:
            return {"retry_reason": None, "retryable": False}
        out = {"retry_reason": reason, "retryable": True}
        out.update(self._audio_metrics())
        if (out["words"] > AUDIO_RETRY_MAX_WORDS
                or out["audio_ms"] > AUDIO_RETRY_MAX_AUDIO_MS):
            # A runaway, not a loss: see AUDIO_RETRY_MAX_WORDS.
            out["retryable"] = False
            out["not_retryable_why"] = "oversized"
        elif self._retries_this_turn >= AUDIO_RETRY_LIMIT:
            out["retryable"] = False
            out["not_retryable_why"] = "already_retried"
        return out

    async def retry_response(self, nudge: Optional[str] = None) -> bool:
        """Ask the gateway for this turn's reply again, once.

        `nudge` is the user text item to put in front of the model; the
        default is AUDIO_RETRY_NUDGE, written for a reply whose voice was
        lost. A reply that never began gets UNANSWERED_NUDGE from the runner
        instead, because "say it again" is the wrong prompt for a character
        who has not said anything.

        The recovery for both audio defects: a reply whose audio stopped short
        of its own transcript, or never came at all, is dropped and ONE fresh
        response is requested for the same participant turn.

        The recipe is a cancel, a user TEXT item (AUDIO_RETRY_NUDGE) and a
        response.create, and it is that and not the bridge's usual
        silence-commit-create because the usual one was measured not to work
        here. Every abandoned reply seen live came back only when the
        participant next spoke; the obvious reading - that a commit and a
        create are what revive it - was tried and is false: after a dead reply
        a commit of 300 ms of silence produced nothing, a commit of 1.2 s of
        room noise produced nothing, and both turns fell to the 45 s watchdog
        (61 s of dead air, worse than the 47 s they were meant to fix). What
        the participant's utterance supplies is new CONTENT for the model to
        answer, and a text item supplies it too: first delta 0.23 s after the
        create, a complete reply with its audio stream closed. So the retry
        does at 8 s, with a prompt the record shows, what a real participant
        would otherwise do by accident after 45 s of dead air.

        Bounded by AUDIO_RETRY_LIMIT per turn, by count and not by hope: False
        means the turn has had its retry and the caller finalises the reply as
        truncated with the existing detection. The floor check and the
        interruption exclusion are the caller's - see the runner - because the
        room's floor and the participant's VAD live there.
        """
        if self._retries_this_turn >= AUDIO_RETRY_LIMIT or self.ws is None:
            return False
        # Harmless when nothing is active; on a family where the dead reply is
        # still nominally open it is the cancel that lets the create through.
        # Sent directly rather than via cancel_response: this is not a barge-in
        # and must not mark the NEXT reply as one we cut off.
        await self._send({"type": "response.cancel"})
        self._retry_head_id = self._response_created_id
        if self._response_created_id:
            # An absent reply is still nominally open under its own id; its
            # done, if the cancel draws one, is that reply's and not the
            # retry's.
            self._cancelled_ids.add(self._response_created_id)
        self._end_response()
        self._deferred = None
        self._agent_buffer = ""
        # The runner starts the turn's text over for a retry; the reply's
        # item lines start over with it, or the abandoned head would come
        # back joined to the answer when that resumes under the same id.
        self._reset_items()
        self._cancelled_by_us = False
        self._retries_this_turn += 1
        self._retry_in_flight = True
        with trace_context(self, "retry"):
            await self.prompt_response(nudge or AUDIO_RETRY_NUDGE)
        return True

    async def replay_input(self, pcm16: bytes) -> bool:
        """Put the participant's own recent speech in front of the model again
        and ask once more, on the turn's one retry.

        The recovery for a commit + response.create the gateway simply never
        answered (`reply_missing`), and for the line that was in flight when
        the gateway died under an encounter. Measured live (2026-09-14): the
        text-item nudge does draw a reply from a socket that ignored one
        create, but the reply answers the nudge, not the participant — a
        "Good morning." that the gateway dropped came back as a SECOND scene
        opening ("You booked this meeting. What's on your mind."). What the
        participant's own utterance supplies is content the model answers as
        itself, so the retry hands the gateway that utterance again: the
        runner keeps the participant's audio since the last transcript the
        gateway returned (see RealtimeVoiceSessionRunner._replay_speech,
        which also compacts the silences out of it) and this appends it,
        commits it and asks.

        Counted against the same AUDIO_RETRY_LIMIT as a nudge, and the commit
        here is deliberately NOT commit_input: that method resets the retry
        budget for a new participant turn, and a replay that reset it would
        be a loop. False when the budget is spent, the socket is gone, or
        there is nothing to replay; the caller then records why.
        """
        if (self._retries_this_turn >= AUDIO_RETRY_LIMIT or self.ws is None
                or not pcm16):
            return False
        if self._memory_ops:
            await self._memory_ready("replay")
        await self._send({"type": "response.cancel"})
        self._retry_head_id = self._response_created_id
        if self._response_created_id:
            self._cancelled_ids.add(self._response_created_id)
        self._end_response()
        self._deferred = None
        self._agent_buffer = ""
        # The runner starts the turn's text over for a retry; the reply's
        # item lines start over with it, or the abandoned head would come
        # back joined to the answer when that resumes under the same id.
        self._reset_items()
        self._cancelled_by_us = False
        self._retries_this_turn += 1
        self._retry_in_flight = True
        self._replay_in_flight = True
        # Appended in 100 ms pieces, the size the runner's own pump sends, so
        # a gateway that sizes its buffers on the frames it sees is not handed
        # one 40 s frame.
        step = CLIENT_RATE * 2 // 10
        for i in range(0, len(pcm16), step):
            await self.send_audio(pcm16[i:i + step])
        self.pending_input = 0
        # Tagged as a replay, so its transcript is not recorded as a second
        # participant turn when the original commit's transcript turns up
        # after all (seen twice in the archive; see the runner's
        # _record_user_turn).
        with trace_context(self, "replay"):
            self._tag_commit(replay=True)
            await self._send({"type": "input_audio_buffer.commit"})
            self._response_active = True
            self._requested = True
            self._response_started_at = time.time()
            self._response_saw_output = False
            await self._send({"type": "response.create"})
            return True

    async def answer_tool_call(self, call_id: Optional[str], output: str) -> bool:
        """Give the model the result of a function call it made: a
        function_call_output item for `call_id`, and nothing else (as on
        fix/gemini-native 69e6fbb). Whether a reply is then asked for is the
        runner's decision (see tool_output_for), and on the gpt route it asks
        only once the reply that made the call is over, since a
        response.create during it is refused. False when there is no call id
        or no socket to send it on."""
        if not call_id or self.ws is None:
            return False
        await self._send({
            "type": "conversation.item.create",
            "item": {"type": "function_call_output", "call_id": call_id,
                     "output": output},
        })
        return True

    async def prompt_response(self, text: str, *,
                              role: Optional[str] = None) -> None:
        """Put a user TEXT item in front of the model and ask it to reply.

        The recipe behind every recovery on this gateway, and behind the
        room grant on native-audio (grant_via_text_prompt): a text item is new
        CONTENT for the model to answer, which is what a commit of silence is
        not. No cancel here — callers that need one (retry_response) send it
        first — and no budget: the callers keep the books. The reply it draws
        is a requested one (`_requested`), so REQUEST_UNANSWERED_S watches it
        like any other.

        The item's role is `role`, else this session's `nudge_role`: "user"
        unless GroupRoom.open made it ROOM_NUDGE_ROLE's "system" on a gpt
        room member (pipeline 2026-10-01a), because a user item is a line the
        participant said, and the character remembers it as theirs. System
        input_text items were accepted by the gateway on 2026-09-30; whether
        a system nudge draws the answer a user one does was measured on
        2026-10-01: 3 of 3 answered the participant's question, as 3 of 3
        user nudges did, none talking about the nudge. ROOM_NUDGE_ROLE=user
        puts the user item back.
        """
        if self._memory_ops:
            await self._memory_ready("prompt")
        await self._send({
            "type": "conversation.item.create",
            "item": {
                "type": "message", "role": role or self.nudge_role or "user",
                "content": [{"type": "input_text", "text": text}],
            },
        })
        self._response_active = True
        self._requested = True
        self._response_started_at = time.time()
        self._response_saw_output = False
        self._request_hold_s = 0.0           # see expect_commit_reply
        self._discard_next_created = False   # see cancel_response
        self._unnamed_cancel = self._recancel_on_created = False
        with trace_context(self, "prompt_response"):
            await self._send({"type": "response.create"})

    def _response_stalled(self) -> bool:
        """True when a reply is nominally in flight but has produced nothing
        for longer than any reply plausibly takes.

        Measured from the last sign of life, not from the request, so a long
        reply that is still streaming audio is never mistaken for a dead one.
        A stall is what a lost response.done looks like from here, and it is
        what the module docstring's "alive but permanently mute" session looks
        like too."""
        if not self._response_active:
            return False
        last = max(self._response_started_at, self._last_output_at)
        return last > 0.0 and (time.time() - last) > RESPONSE_STALL_S

    def clear_response_state(self) -> None:
        """Force the in-flight flag down after a timeout, so one stalled reply
        cannot mute every character that follows it. The auto-fire latch goes
        with it: a reply that timed out will not emit the response.done that
        would otherwise clear it, and leaving it up makes commit_turn() skip
        the very commit this call exists to unblock."""
        self._end_response()

    async def request_response(self) -> None:
        """Ask the current character to speak."""
        if self._response_active and not self._response_stalled():
            return
        if self._memory_ops:
            await self._memory_ready("create")
        # A stale flag is overridden rather than obeyed. events() normally
        # times the stall out first and says so; this is the backstop for a
        # session whose events() is not being drained at that moment, so that
        # the worst a lost response.done can cost is one turn rather than
        # every turn that follows it.
        self._response_active = True
        self._requested = True
        self._response_started_at = time.time()
        self._response_saw_output = False
        self._request_hold_s = 0.0           # see expect_commit_reply
        self._discard_next_created = False   # see cancel_response
        self._unnamed_cancel = self._recancel_on_created = False
        with trace_context(self, "request_response"):
            await self._send({"type": "response.create"})

    async def commit_turn(self, *, probe: bool = False) -> bool:
        """Close the participant's turn and ask for a reply. Required, the
        gateway will not do this on its own. `probe` tags the commit as a
        silence probe's pad (see commit_probe), never the participant's.

        True when the commit went out; False when a reply already in flight
        made this a no-op (the turn clock's commit_sent reads it)."""
        if self._response_active and not self._response_stalled():
            return False
        if self.autofire_active and time.time() - self._last_output_at < 15:
            # The bridge is already answering this turn; a commit + create
            # here produces a second, paraphrased reply on top of it.
            return False
        # 100 ms at the rate the gateway reads. pending_input counts bytes as
        # they went on the wire, i.e. AFTER send_audio's resample, so the bar
        # is derived from input_rate: the old fixed 3200 was 100 ms only at
        # 16 kHz and would read as 67 ms of a 24 kHz buffer.
        if self.pending_input < self.input_rate * 2 // 10:
            # Committing an empty buffer kills the session on this bridge;
            # pad with 300 ms of silence if an auto-fire consumed the audio.
            # The pad is CLIENT_RATE PCM, like everything send_audio takes.
            await self.send_audio(b"\x00" * (CLIENT_RATE * 2 * 3 // 10))
        with trace_context(self, "silence_probe" if probe else "participant_commit"):
            await self.commit_input(probe=probe)
            if is_openai_realtime(self.model):
                # Through the bridge, the commit itself starts the reply on the
                # OpenAI route; an explicit response.create on top is rejected
                # (active-response conflict) and can yield a second reply.
                self.expect_commit_reply()
                return True
            await self.request_response()
            return True

    def expect_commit_reply(self, hold_s: float = 0.0) -> None:
        """Book the reply a commit has just started as one we asked for.

        For the families where the commit itself starts the reply (the gpt
        route): commit_turn, and GroupRoom.give_floor since 2026-09-23e, which
        used to send a response.create behind the commit instead. The reply
        still needs a stall clock, or _response_stalled has nothing to measure
        from and a reply this route loses latches _response_active for the
        rest of the encounter; request_response sets these on every other
        route. `_requested` also makes REQUEST_UNANSWERED_S watch it, and
        keeps response.created from reading it as an auto-fire.

        `hold_s` is how long a caller will itself wait for this reply before
        asking again (GroupRoom.give_floor's ROOM_GRANT_UNANSWERED_S): the
        bridge's REQUEST_UNANSWERED_S then starts counting only after it, so
        a grant waiting 6 s and the bridge's own 6 s bar cannot both ask for
        the same commit's reply (room pacing 2026-09-24a)."""
        self._response_active = True
        self._requested = True
        self._response_started_at = time.time()
        self._response_saw_output = False
        self._request_hold_s = max(0.0, float(hold_s or 0.0))

    async def cancel_response(self, *, discard_tail: bool = True) -> None:
        """Barge-in: stop the agent mid-utterance. Sent unconditionally, because
        response.cancel is harmless when nothing is active and a bridge
        auto-fired reply has to be cancellable too.

        `discard_tail`: whatever the gateway still sends for this reply after
        the cancel is dropped in events() and summarised as cancelled_output
        (see cancelled_output_discard; gpt and cascade families). The room's
        suppression of an unsolicited reply passes False, because there the
        tail is what the hold is made of and a later grant can adopt it.

        The reply's whole state is dropped here (_end_response). A cancelled
        response may never produce the
        response.done that would otherwise clear autofire_active, and a latched
        autofire_active deadlocks the encounter: the runner's turn loop reads
        the flag, believes the bridge is already answering, and skips
        commit_turn() — so no new response is ever created, so no response.done
        ever arrives, and the agent goes permanently silent after one barge-in.
        """
        await self._send({"type": "response.cancel"})
        # Read at this reply's response.done (which on this gateway arrives bare,
        # exactly like a truncation) so a line the participant chose to cut off
        # is never re-spoken to them. The id is what does this on a gateway
        # that names its replies - whenever that done arrives, even after the
        # participant's next commit; the flag is the fallback for one that
        # does not. See _response_created_id and _retry_verdict.
        if self._response_created_id:
            self._cancelled_ids.add(self._response_created_id)
            if discard_tail and self.discards_cancelled_output:
                # THE PHANTOM TURN (issue #23, diag track3 fake_cancel_tail):
                # the gateway sends 0.15-0.4 s of audio and the transcript
                # frames after a cancel, and each of them used to re-bind the
                # reply (the delta branch below), put _response_active and
                # autofire_active back up and reach the runner as audio of a
                # reply that had just been closed out: a second
                # assistant_started, a false agent_audio_short and an audible
                # blip after the participant cut the character off. Named
                # here, the tail is dropped before any of that bookkeeping.
                self._discard_ids.setdefault(self._response_created_id, {
                    "audio_bytes": 0, "audio_deltas": 0, "text": "",
                    "transcripts": [], "frames": 0})
                while len(self._discard_ids) > 16:
                    # A done that never came; its later frames are still
                    # dropped, and reported one by one (see _discard_frame).
                    self._close_discard(next(iter(self._discard_ids)))
        elif (discard_tail and self.discards_cancelled_output
                and self._retry_in_flight):
            # The same cut in a retry's window: retry_response has sent its
            # response.create and the gateway has not yet named the reply,
            # so there was nothing to put in the discard set and the retry's
            # answer then played after the participant had cut in (a second
            # assistant_started, the phantom turn by another door). The
            # gateway handles our frames in order, so the next reply it
            # creates is the retry's, and it is cancelled like the head was;
            # it is marked for discard when its response.created names it.
            # The head the retry abandoned is dropped too, because the
            # gateway can answer a retry by resuming it under its own id.
            # Its done has usually come already (that done is what the retry
            # answered), so its name comes off _done_ids: the done a resumed
            # reply ends with is then read, and closes the discard's summary.
            self._discard_next_created = True
            head = self._retry_head_id
            if head:
                self._done_ids.discard(head)
                self._created_ids.add(head)
                self._cancelled_ids.add(head)
                self._discard_ids.setdefault(head, {
                    "audio_bytes": 0, "audio_deltas": 0, "text": "",
                    "transcripts": [], "frames": 0})
        self._cancelled_by_us = True
        self._drop_deferred("cancelled")
        self._end_response()

    def _to_client_rate(self, pcm: bytes) -> bytes:
        if GATEWAY_OUTPUT_RATE == CLIENT_RATE:
            return pcm
        converted, self._resample_state = _ratecv(
            pcm, GATEWAY_OUTPUT_RATE, CLIENT_RATE, self._resample_state
        )
        return converted

    async def _frames(self) -> AsyncIterator[Optional[str]]:
        """Raw gateway frames, with a None every RECV_POLL_S of quiet.

        Two reasons this is recv() in a loop rather than `async for raw in
        self.ws`. The None is one: it gives events() a heartbeat on which to
        notice a reply that has stopped producing, which a blocking read never
        would. The other is that the websockets iterator swallows a clean close
        and simply stops — the exact silent ending this module must not have —
        while recv() raises ConnectionClosedOK and can be reported.

        The socket is captured once: close() drops self.ws to None right after
        closing it, and reading the attribute per frame would turn a teardown
        race into an AttributeError out of the pump."""
        ws = self.ws
        while True:
            timeout = RECV_POLL_S
            if self._deferred is not None:
                # A held truncation verdict is re-examined every quarter
                # second: the participant's first hinted frame, or the end of
                # the quiet window, is acted on within that.
                left = self._deferred["quiet_until"] - time.time()
                timeout = min(timeout, 0.25, max(0.02, left + 0.01))
            if self._audio_watching():
                # Wake when the audio-absent bar is reached rather than up to a
                # whole poll interval later: a participant sitting in dead air
                # is charged for every one of those seconds.
                # ...and no less than once a second, so the hold that the
                # participant's own talking puts on the clock is released within
                # a second of them stopping rather than a poll interval later.
                bar = self._absent_bar()
                left = bar - (time.time() - self._audio_absent_since())
                timeout = min(timeout, 1.0, max(0.25, left + 0.01))
            elif (self._response_active and self._requested
                    and not self._response_saw_output):
                # The same for a request that has drawn nothing yet: measured
                # live, a 6 s bar checked every 5 s fired at 8-11 s.
                left = (REQUEST_UNANSWERED_S + self._request_hold_s) - (
                    time.time() - max(self._response_started_at,
                                      self._audio_absent_hold))
                timeout = min(timeout, 1.0, max(0.25, left + 0.01))
            try:
                # Python 3.11's wait_for can swallow pump cancellation when
                # recv finishes in the same loop turn. Keep the read in this
                # task, and end its deadline before handing a frame upstream.
                async with asyncio.timeout(timeout):
                    raw = await ws.recv()
            except asyncio.TimeoutError:
                yield None
            else:
                yield raw

    async def events(self) -> AsyncIterator[dict]:
        if not self.ws:
            raise RuntimeError("connect() first")
        # Set from whichever exception ends the loop, and yielded on the way
        # out. See the tail of this method: no exit from here is silent.
        closing = "the gateway closed the realtime session"
        # Says that somebody is reading this socket, which is what makes an ack
        # observable at all. update_instructions answers None while this is
        # down, rather than mistaking an undrained session for a refused brief.
        self._events_running = True
        # See _memory_ready's deadlock guard. Re-read at every wake, because
        # the task that resumes a generator is whoever awaits its next item.
        self._events_task = asyncio.current_task()
        try:
            async for raw in self._frames():
                self._events_task = asyncio.current_task()
                if self._memory_ops or self._memory_outbox:
                    # Room memory hygiene: what an operation run from another
                    # task, or the ordering gate, has to report; the
                    # operations that have waited too long; and those that
                    # may go now (a reply-start of ours that drew nothing, a
                    # reply that outlived _OPEN_REPLY_MAX_S), on any frame or
                    # quiet poll.
                    self._expire_memory_ops()
                    if self._memory_ops:
                        try:
                            await self._kick_ops()
                        except Exception as exc:  # noqa: BLE001 - see below
                            self.memory_errors += 1
                            self._memory_outbox.append({
                                "type": "memory_op_error", "op": "kick",
                                "item_id": None, "response_id": None,
                                "code": "internal", "param": "",
                                "message": repr(exc), "context": {},
                                "recovery": None})
                    while self._memory_outbox:
                        yield self._memory_outbox.pop(0)
                pending = self._deferral_verdict()
                if pending is not None:
                    # A truncation verdict whose quiet window has run out, or
                    # that something overtook (see AUDIO_RETRY_QUIET_S). Only
                    # the first kind is offered for retry.
                    yield pending
                if self._audio_absent():
                    # The reply's words came and its voice did not (see
                    # AUDIO_ABSENT_S). Checked on every wake, not only on quiet
                    # ones, because the wire can carry the participant's
                    # transcription frames through the whole of a dead reply.
                    # The turn is closed out exactly as the general stall below
                    # closes it, and the runner is told it may ask once more.
                    waited = round(time.time() - self._audio_absent_since())
                    verdict = self._retry_verdict("absent")
                    retried = self._retry_in_flight
                    undelivered = self._undelivered("absent_done")
                    self._end_response()
                    self._cancelled_by_us = False
                    yield {"type": "response_done", "interrupted": True,
                           "audio_absent": True, "retried": retried,
                           "waited_s": waited, **verdict,
                           **({"undelivered": undelivered} if undelivered else {})}
                    if not verdict["retryable"]:
                        yield {
                            "type": "error", "recoverable": True,
                            "message": (
                                f"the gateway sent the words of a reply and "
                                f"no voice for {waited}s; the turn was cut off"
                            ),
                        }
                if self._output_stalled():
                    # The reply's voice arrived and the gateway then went
                    # silent without ever closing it (see AUDIO_ABSENT_S). The
                    # turn is closed as heard: a delivery short of its words is
                    # a truncation and offered for retry like any other, one
                    # that is whole is simply a reply whose done never came,
                    # and the participant's next turn must not wait 45 s on it.
                    waited = round(time.time() - self._audio_absent_since())
                    unterminated = not self._response_audio_closed
                    verdict = self._retry_verdict(
                        "truncated" if self._truncated(unterminated) else None)
                    retried = self._retry_in_flight
                    self._end_response()
                    self._cancelled_by_us = False
                    cut = verdict.get("retry_reason") is not None
                    yield {"type": "response_done", "interrupted": cut,
                           "audio_unterminated": unterminated,
                           "output_stalled": True, "retried": retried,
                           "waited_s": waited, **verdict}
                    if cut and not verdict.get("retryable"):
                        yield {
                            "type": "error", "recoverable": True,
                            "message": (
                                f"the gateway stopped mid-reply and sent "
                                f"nothing for {waited}s; the turn was cut off "
                                "mid-sentence"
                            ),
                        }
                if self._retry_unanswered():
                    # The one retry this turn gets went unanswered. Give the
                    # turn back to the participant now rather than after
                    # RESPONSE_STALL_S: the words they were shown are recorded
                    # as a cut-off turn, the retry's outcome as not recovered.
                    waited = round(time.time() - self._audio_absent_since())
                    self._end_response()
                    self._cancelled_by_us = False
                    yield {"type": "response_done", "interrupted": True,
                           "audio_absent": True, "retried": True,
                           "retry_reason": None, "retryable": False,
                           "waited_s": waited}
                    yield {
                        "type": "error", "recoverable": True,
                        # The runner reads this flag: a socket that has now
                        # ignored a request AND its retry is, on every live
                        # measurement, a socket the gateway is about to drop
                        # (22-38 s later, no close frame). The 1:1 runner
                        # rebuilds the session at once rather than sitting
                        # out that wait, and replays the participant's
                        # unanswered speech into the new one.
                        "retry_unanswered": True,
                        "waited_s": waited,
                        "message": (
                            f"the gateway did not answer the retry for {waited}s; "
                            "the turn was abandoned"
                        ),
                    }
                if self._request_unanswered():
                    # A reply we asked for and never heard the first frame of
                    # (see REQUEST_UNANSWERED_S). No turn was ever begun, so
                    # there is nothing to finalise; the latch comes down so the
                    # participant's next turn is not refused, and the runner is
                    # told it may ask once more — with a prompt, since a commit
                    # of silence is what just went unanswered.
                    waited = round(time.time() - max(
                        self._response_started_at, self._audio_absent_hold))
                    self._end_response()
                    yield {"type": "reply_missing", "waited_s": waited,
                           "retryable": (self._retries_this_turn
                                         < AUDIO_RETRY_LIMIT)}
                if raw is None:
                    # Quiet wire. That is ordinary between turns, and a fault
                    # only when a reply we asked for has produced nothing at
                    # all: a lost response.done leaves _response_active latched
                    # and every later commit_turn() is a silent no-op, so the
                    # participant goes on talking to a character that will
                    # never answer again — the encounter is muted for good and
                    # nothing anywhere says why.
                    if not self._response_stalled():
                        continue
                    waited = round(
                        time.time()
                        - max(self._response_started_at, self._last_output_at)
                    )
                    partial = self._response_saw_output
                    retried = self._retry_in_flight
                    self._end_response()
                    if partial:
                        # Part of the reply was spoken to the participant and
                        # is already in the assistant WAV. Close that turn so
                        # the words survive in the transcript rather than
                        # vanishing from it, or being glued onto the front of
                        # whatever this character says next.
                        yield {"type": "response_done", "interrupted": True,
                               "retried": retried}
                    yield {
                        # `recoverable`: the encounter goes on past this. The
                        # runner relays it as a notice, not as an `error` the
                        # page would read as the server declaring the
                        # encounter failed (see _pump_events in the runner).
                        "type": "error", "recoverable": True,
                        # Two different failures, and the message says which.
                        # "No reply" was false whenever part of one had already
                        # arrived. The runner now also carries the `interrupted`
                        # flag above onto the turn itself, so the record says
                        # the same thing twice, in the two channels an analyst
                        # reads separately (see the module docstring).
                        "message": (
                            f"the gateway stopped mid-reply and sent nothing "
                            f"for {waited}s; the turn was cut off "
                            f"mid-sentence"
                            if partial else
                            f"no reply from the gateway after {waited}s; "
                            "abandoning the turn"
                        ),
                    }
                    continue
                try:
                    ev = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                etype = ev.get("type", "")
                if self.debug_log is not None:
                    self.debug_log.append((time.time(), etype, str(ev)[:160]))

                if self.track_items and isinstance(ev, dict):
                    # Room memory hygiene (pipeline 2026-10-01a). Before the
                    # cancelled-tail discard below, which drops a cut reply's
                    # output_item frames: its items have to be known to be
                    # deleted. An operation waiting for this reply's done
                    # (or for the reply open beside it to end, or for the
                    # gateway to name a told note) runs now, from here, so
                    # nothing of the reply can be added after its delete
                    # (rule 1). Nothing in here may end the session: any
                    # exception in it is reported as a memory_op_error and
                    # the frame goes on as if untracked.
                    try:
                        self._track_items(etype, ev)
                        if etype == "conversation.item.deleted":
                            await self._on_item_deleted(ev.get("item_id"))
                        elif self._memory_ops and etype in (
                                "response.done", "conversation.item.added",
                                "conversation.item.created",
                                "conversation.item.done"):
                            await self._kick_ops()
                    except Exception as exc:  # noqa: BLE001 - see above
                        self.memory_errors += 1
                        self._memory_outbox.append({
                            "type": "memory_op_error", "op": "track",
                            "item_id": None, "response_id": None,
                            "code": "internal", "param": etype,
                            "message": repr(exc), "context": {},
                            "recovery": None})
                    while self._memory_outbox:
                        yield self._memory_outbox.pop(0)

                if etype == "session.updated":
                    # The one frame anywhere that proves a brief landed. Handed
                    # to whoever is waiting in update_instructions, and of no
                    # interest to the runner, so it is not yielded on.
                    self._update_ack.set()
                    continue

                if etype == "input_audio_buffer.committed":
                    # Names the item a commit of ours became, so the transcript
                    # that follows (same item_id, measured 2026-09-23 on
                    # gpt-realtime-2.1) can be matched to the commit's tag:
                    # probe pad, replayed line, or the participant's turn and
                    # how much voice was in it. Not yielded.
                    self._saw_committed = True
                    if self._commit_tags:
                        tag = self._commit_tags.pop(0)
                        item = ev.get("item_id")
                        if item:
                            self._item_tags[item] = tag
                            # Bounded like the queue it came from, and so is
                            # the audio the oldest of them still hold.
                            while len(self._item_tags) > 16:
                                self._item_tags.pop(next(iter(self._item_tags)))
                            for old in list(self._item_tags.values())[:-COMMIT_AUDIO_TAGS]:
                                old.pop("pcm", None)
                                old.pop("check", None)
                    continue

                # The bridge auto-fires responses without going through
                # request_response(). Detect that first — an auto-fired reply
                # is one whose deltas arrive while _response_active is still
                # False — then mark the session active anyway, so responding()
                # and cancel_response() track auto-fired replies too. Order
                # matters: setting _response_active before the autofire test
                # would make every reply look like one we asked for.
                frid = ev.get("response_id")
                if (self._discarding(frid) and etype.startswith("response.")
                        and etype not in ("response.created", "response.done",
                                          "response.function_call_arguments.done")):
                    # A reply cancel_response stopped, still streaming (see
                    # cancel_response and cancelled_output_discard). Dropped
                    # BEFORE the bookkeeping below, and that is the point:
                    # none of it may run for this frame. Re-binding
                    # _response_created_id to it, or raising _response_active,
                    # autofire_active or _response_saw_output, is what turned
                    # the tail into a new turn. And because nothing is raised,
                    # its response.done can be read as stale without the 45 s
                    # latch that reading caused when those flags WERE raised
                    # (the delta branch's comment). What is dropped is not
                    # lost: it is summed per reply and handed on at the done.
                    # A tool call's arguments still go through, as before.
                    late = self._discard_frame(frid, etype, ev)
                    if late is not None:
                        yield late
                    continue

                if etype == "response.created" and self._discard_next_created:
                    # The retry's reply a barge-in cut off before it had a
                    # name (see cancel_response). Named now, and discarded
                    # like any cancelled tail: none of the bookkeeping below
                    # runs for it, so it raises no flag and its done is read
                    # as stale. Known as created, or that done would be
                    # counted a phantom and its summary never written.
                    self._discard_next_created = False
                    recancel = self._recancel_on_created
                    self._unnamed_cancel = self._recancel_on_created = False
                    crid = (ev.get("response") or {}).get("id")
                    if crid:
                        self._names_replies = True
                        self._created_ids.add(crid)
                        self._cancelled_ids.add(crid)
                        entry = self._discard_ids.setdefault(crid, {
                            "audio_bytes": 0, "audio_deltas": 0, "text": "",
                            "transcripts": [], "frames": 0})
                        if recancel:
                            # cancel_unheard_reply's cancel missed (the
                            # gateway said response_cancel_not_active before
                            # it created this reply), so this reply is live:
                            # cancel it now it exists. Marked on its
                            # cancelled_output summary.
                            await self._send({"type": "response.cancel"})
                            entry["recancelled"] = True
                        if self.track_items:
                            # Never relayed and never a hold, so nothing else
                            # would ever name it to the runner: a reply the
                            # participant cut off in a retry's window, before
                            # it existed. Its items are still generated into
                            # this conversation; the runner forgets them
                            # (pipeline 2026-10-01a).
                            yield {"type": "memory_reply_unplayed",
                                   "response_id": crid,
                                   "why": "cut_before_named"}
                        continue

                if etype == "response.created":
                    # A reply the gateway is starting is not the one we cut off.
                    self._cancelled_by_us = False
                    if (not self._response_active
                            and autofire_visible_at_created(self.model)):
                        # origin/main 210fbfc: on the gpt route the first audio
                        # can trail response.created by several seconds, and a
                        # commit + response.create sent in that gap is rejected
                        # as an active-response conflict. So on the families
                        # where created is the signal, mark the auto-fire here
                        # rather than at the first delta -- and start its stall
                        # clock, because a reply nobody asked for has no other.
                        #
                        # Gated per family rather than taken unconditionally:
                        # on plain flash ours is the measurement, a created that
                        # never becomes a delta does happen there, and a latched
                        # autofire_active mutes the encounter for good (see
                        # cancel_response).
                        self.autofire_active = True
                        self._last_output_at = time.time()
                        if not self._response_started_at:
                            self._response_started_at = self._last_output_at
                    if self._deferred is not None:
                        # The gateway resumed on its own behind a bare done:
                        # that is what it does after interrupting itself for
                        # speech it heard, once the speech stops. The held
                        # verdict is closed out first so the head's turn ends
                        # before this reply's first delta opens the next.
                        self._drop_deferred("gateway_resumed")
                        pending = self._deferral_verdict()
                        if pending is not None:
                            yield pending
                    rid = (ev.get("response") or {}).get("id")
                    if rid:
                        # This reply is now the one in flight - whether we
                        # asked for it (request_response, retry_response) or
                        # the gateway started it. Every check on a later done
                        # is against this name; see _response_created_id.
                        self._names_replies = True
                        self._created_ids.add(rid)
                        if rid != self._response_created_id:
                            # A NEW reply: its own words and its own audio
                            # start from nothing, whatever the previous one
                            # left (a reply the gateway starts without ever
                            # closing the last one). This is also what makes
                            # the next transcript chunk `first` (see the delta
                            # branch), so a continuation is never glued to a
                            # head.
                            self._response_text = ""
                            self._agent_buffer = ""
                            self._response_audio_bytes = 0
                            self._response_output_items = 0
                            self._restreaming = False
                        self._response_created_id = rid

                if etype.startswith("response.") and etype.endswith(".delta"):
                    self._last_output_at = time.time()
                    drid = ev.get("response_id")
                    if drid and self._response_created_id is None:
                        # Output under a name with no response.created since
                        # the reply in flight began: the gateway is continuing
                        # a reply this bridge had closed out. Measured live in
                        # two shapes - a retry's answer arrives as the
                        # abandoned reply resuming under its own id (no new
                        # created at all), and a reply we cancelled keeps
                        # streaming. Bound here so its done can end it; read as
                        # stale, that done left the flags up for 45 s. (A reply
                        # cancel_response stopped with its tail discarded never
                        # gets here: see the discard at the top of this loop,
                        # which raises no flag and so can leave none up.)
                        self._names_replies = True
                        self._created_ids.add(drid)
                        self._done_ids.discard(drid)
                        self._response_created_id = drid
                        if self.track_items:
                            # The memory mirror reads it the same way: not
                            # done any more, so an operation on it waits for
                            # the done it ends with (rule 1, 10-01a).
                            self._reply_done_seen.pop(drid, None)
                            self._open_replies[drid] = time.time()
                            self._reply_start_at = 0.0
                    if not self._response_active:
                        self.autofire_active = True
                        # An auto-fired reply starts its own stall clock: it was
                        # never requested, so nothing else has started one, and
                        # a reply with no clock can never be timed out. The
                        # retry budget is deliberately NOT reset here: see
                        # commit_input.
                        self._response_started_at = self._last_output_at
                    self._response_active = True
                    # This reply has been heard. Only such a reply is worth
                    # closing out when the socket or the gateway abandons it
                    # mid-turn; one that produced nothing has no turn to write.
                    self._response_saw_output = True

                if etype == "response.output_item.added":
                    # Counted for the record only (output_items on
                    # response_done); the item itself is not otherwise read.
                    self._response_output_items += 1

                if etype in ("response.output_audio.delta", "response.audio.delta"):
                    akey = ev.get("response_id") or self._response_created_id
                    if not self._response_audio_seen or akey != self._first_audio_key:
                        self.first_audio_at = time.time()
                        self._first_audio_key = akey
                    self._response_audio_seen = True
                    try:
                        pcm = base64.b64decode(ev.get("delta") or "")
                        self._response_audio_bytes += len(pcm)
                    except (binascii.Error, ValueError) as exc:
                        # One malformed audio frame must cost one chunk, not
                        # the encounter. Unguarded, this raise leaves events()
                        # entirely, trips run()'s finally in the runner and
                        # drops the participant mid-conversation — loud on
                        # screen, but with nothing in the record saying why.
                        # Reported per chunk rather than counted: a gateway
                        # sending corrupt audio at all is not a normal
                        # condition, and a row per occurrence is the record an
                        # analyst needs to see how much audio was lost.
                        #
                        # `transient` says the session survived this: one chunk
                        # of audio is gone, the turn is not. The per-chunk store
                        # row is the point and stays; what must NOT be per-chunk
                        # is the participant-visible frame the runner builds
                        # from it, because deltas arrive every few tens of
                        # milliseconds and a corrupt run would fill the page
                        # with dozens of identical error banners mid-encounter.
                        # See _pump in server/realtime_voice_session.py, which
                        # shows at most one such notice per reply.
                        yield {
                            "type": "error",
                            "transient": True,
                            "message": (
                                "discarded a corrupt audio frame from the "
                                f"gateway: {exc}"
                            ),
                        }
                        continue
                    if pcm:
                        yield {"type": "agent_audio", "pcm": self._to_client_rate(pcm),
                               "response_id": ev.get("response_id")}

                elif etype in (
                    "response.output_audio_transcript.delta",
                    "response.audio_transcript.delta",
                ):
                    delta = ev.get("delta") or ""
                    if self._restreaming:
                        # See below: the rest of a transcript the gateway is
                        # sending a second time. Swallowed; the .done frame
                        # carries the line once and replaces the buffer.
                        continue
                    probe = delta.strip()
                    if (self._response_text and len(probe) >= 12
                            and len(self._response_text) > len(probe) + 8
                            and self._response_text.startswith(probe)):
                        # THE DOUBLED CAPTION (measured live 2026-09-14, S3C
                        # room, Rafa): inside ONE response id the gateway
                        # streamed the whole transcript, then streamed it
                        # again from the first word — "I stopped keeping the
                        # workarounds up..." twice under resp_04b2f659 — and
                        # the participant's screen showed the line doubled
                        # while the record, which takes the .done frame as
                        # authoritative, kept it once. A delta that restarts
                        # the reply's own opening words is that second pass,
                        # and nothing of it is relayed.
                        self._restreaming = True
                        self.transcript_restreams += 1
                        yield {"type": "transcript_restreamed"}
                        continue
                    # `first`: the opening chunk of a reply as this bridge
                    # counts replies — after a response.created, a cancel, a
                    # commit or a retry. Chunks within one reply are joined
                    # with nothing between them, correctly, because a chunk
                    # boundary usually falls mid-word; the boundary between
                    # a reply the participant cut off and the gateway's
                    # continuation of it (cancel is inert on Gemini) is not
                    # such a seam, and joining across it is how "or notIt
                    # needed to be said" reached the record. The runner puts
                    # the space back at exactly these boundaries and nowhere
                    # else.
                    first = not self._response_text
                    # `item_start`: the opening chunk of the reply's second or
                    # later output item. gpt-realtime-2.1 answered in two
                    # items in 3 of 6 probe replies ("...keep it practical." +
                    # "The date is safe because..."), and the items are
                    # separate sentences with no space between them on the
                    # wire, so this is a seam exactly like `first` and the
                    # runner puts the space back at it (see _resume_seam).
                    item = ev.get("item_id")
                    item_start = bool(item and not first and self._delta_item
                                      and item != self._delta_item)
                    if item:
                        self._delta_item = item
                    self._agent_buffer += delta
                    if (item_start and delta and not delta[0].isspace()
                            and not self._response_text[-1].isspace()):
                        self._response_text += " "
                    self._response_text += delta
                    yield {"type": "agent_transcript_delta", "text": delta,
                           "first": first, "item_start": item_start,
                           "item_id": item,
                           "response_id": ev.get("response_id")}

                elif etype in (
                    "response.output_audio_transcript.done",
                    "response.audio_transcript.done",
                ):
                    text = (ev.get("transcript") or self._agent_buffer).strip()
                    self._agent_buffer = ""
                    self._restreaming = False
                    if text:
                        # One of these arrives per output ITEM, not per reply.
                        # Handed on as the WHOLE reply so far (every item's
                        # line, in order, a space apart), because each
                        # consumer applies it as the authoritative line and
                        # replaces its buffer with it: handed on per item,
                        # the second item's line overwrote the first in the
                        # record, the room's hold and the page's caption
                        # (diag track3 fake_two_items: spoken "Okay, thanks
                        # for that. Six months is a start.", recorded "Six
                        # months is a start."). `item_text` is this item's
                        # own line, `items` how many are in `text`.
                        item = ev.get("item_id")
                        irid = ev.get("response_id") or self._response_created_id
                        line = self._item_line(irid, item, text)
                        self._response_text = line
                        yield {"type": "agent_transcript", "text": line,
                               "item_id": item, "item_text": text,
                               "items": (len(self._item_lines)
                                         if irid and item else 1)}

                elif etype == "conversation.item.input_audio_transcription.completed":
                    raw = (ev.get("transcript") or "").strip()
                    # The gateway's transcriber writes a literal "{}" where it
                    # heard speech it could not transcribe — the "{}" the
                    # researcher saw inside their own lines ("...from your uh
                    # {} likely don't appreciate it"), reproduced live: "{}
                    # Isle Do what I can." for "side... Uh, I'll do what I
                    # can." There is no "{}" in any source of ours; it is the
                    # transcriber's placeholder, and it must not be recorded
                    # as something the participant said. Scrubbed here, at the
                    # one door every participant transcript comes through, and
                    # flagged so the record says a piece of the line is
                    # missing rather than pretending the line was whole.
                    text = _PLACEHOLDER.sub(" ", raw)
                    text = re.sub(r"\s{2,}", " ", text).strip()
                    garbled = text != raw
                    # Which commit this transcript belongs to (see
                    # input_audio_buffer.committed above). `probe` and `replay`
                    # say it is not a new participant turn; `voiced_ms` is how
                    # much voice the commit held, None where it is not known.
                    item_id = ev.get("item_id")
                    tag = self._tag_for(item_id) or {}
                    meta = {"item_id": item_id,
                            **({"room_sequence": tag["room_sequence"]}
                               if "room_sequence" in tag else {}),
                            "probe": bool(tag.get("probe")),
                            "replay": bool(tag.get("replay")),
                            "voiced_ms": tag.get("voiced_ms"),
                            # Where that voice sat: what the rate gate
                            # divides by (pipeline 2026-09-24b).
                            "voiced_span_ms": tag.get("voiced_span_ms"),
                            # When the commit went out, so the runner can
                            # tell a reply to THIS turn from an older one
                            # (pipeline 2026-09-24a; see _withdraw_reply).
                            "committed_at": tag.get("committed_at"),
                            # When they began saying it (issue #50).
                            "spoken_at": tag.get("spoken_at"),
                            # What the commit held, for the speech check
                            # (pipeline 2026-09-30a); None where not kept,
                            # and the check on_commit started for it.
                            "pcm": tag.get("pcm"),
                            "check": tag.get("check"),
                            # The transcriber's own word scores, where the
                            # session asked for them (pipeline 2026-11-06a);
                            # None anywhere else.
                            "confidence": _gates.confidence(ev.get("logprobs"))}
                    if text:
                        yield {"type": "user_transcript", "text": text,
                               "garbled": garbled, **meta}
                    elif raw:
                        # Nothing but placeholders: the participant spoke and
                        # none of it was transcribed. Said as such.
                        yield {"type": "user_transcript", "text": "",
                               "garbled": True, **meta}
                    else:
                        # No line at all for this commit. Not a user_transcript
                        # (nothing arrived to record or route on); said only so
                        # a reply held until the participant's first line is
                        # decided now, while it can still be cancelled
                        # (pipeline 2026-09-28b; the runner's
                        # _hold_first_reply). No other pump reads it, and a
                        # room member's skips it (_pump_member).
                        observe(self, "decision", item_id, "missing", "transcript_empty")
                        yield {"type": "transcript_missing",
                               "why": "transcript_empty", **meta}

                elif etype == "conversation.item.input_audio_transcription.failed":
                    # No transcript is coming for this commit; its tag must not
                    # be left to be paired with the next one's. Said as
                    # transcript_missing, as an empty one is.
                    tag = self._tag_for(ev.get("item_id")) or {}
                    observe(self, "decision", ev.get("item_id"), "failed", "transcript_failed")
                    yield {"type": "transcript_missing", "why": "transcript_failed",
                           **({"room_sequence": tag["room_sequence"]}
                              if "room_sequence" in tag else {}),
                           "item_id": ev.get("item_id"),
                           "probe": bool(tag.get("probe")),
                           "committed_at": tag.get("committed_at")}

                elif etype in ("response.output_audio.done",
                               "response.audio.done"):
                    # The frame that says the audio stream for this reply ended
                    # on purpose. Its ABSENCE behind a response.done is the
                    # gateway abandoning the stream mid-sentence; see
                    # _response_audio_closed. Not yielded — the runner has never
                    # needed a second end-of-reply boundary and giving it one
                    # would be a new way to finalise a turn twice.
                    self._response_audio_closed = True
                    continue

                elif etype == "response.done":
                    # The gateway can repeat response.done for one reply; emit
                    # it once per response id. Checked BEFORE the flags come
                    # down: the repeat can arrive seconds after the first (3.6 s
                    # measured), by which time the reply it names is long over
                    # and the flags belong to the NEXT reply - on this gateway
                    # the retry that replaces a truncated one - which a late
                    # duplicate must not end mid-stream.
                    rid = (ev.get("response") or {}).get("id") or ev.get("response_id")
                    if rid and rid in self._done_ids:
                        continue
                    if rid and self._names_replies and rid not in self._created_ids:
                        # Never response.created on this socket: the phantom
                        # that shadows every bare done here (see
                        # _response_created_id). It names no reply, so it ends
                        # none - above all not the retry that may have just
                        # been issued and is waiting for its own created.
                        self.phantom_dones += 1
                        continue
                    current = (not rid or not self._names_replies
                               or rid == self._response_created_id
                               # Output arrived under no new name since the
                               # reply in flight began (see the delta branch):
                               # whatever this bridge asked for, THIS is the
                               # reply that answered, and this is its end.
                               or (self._response_created_id is None
                                   and self._response_active
                                   and self._response_saw_output))
                    cancelled = rid in self._cancelled_ids
                    discarded = bool(rid) and rid in self._discard_ids
                    if rid:
                        self._done_ids.add(rid)
                        self._created_ids.discard(rid)
                        self._cancelled_ids.discard(rid)
                    if discarded:
                        # The end of a reply whose tail was dropped (see the
                        # discard at the top of this loop). What was dropped
                        # goes on the record now, and the done is stale by
                        # construction: nothing of this reply re-armed a flag
                        # after its cancel, so there is no in-flight state of
                        # its to put down and it must not end the reply that
                        # may be streaming now.
                        yield self._cancelled_output(rid, self._close_discard(rid))
                        current = False
                    if not current:
                        # A reply that is over from this bridge's point of view
                        # - cancelled by us, or closed out by a watchdog - and
                        # whose done the gateway has only now got round to.
                        # Handed on marked, so a pump can drop a latch it holds
                        # on that reply, and never as a boundary of the reply
                        # now streaming.
                        self.stale_dones += 1
                        yield {"type": "response_done", "stale": True,
                               "audio_unterminated": False, "retried": False,
                               "retry_reason": None, "retryable": False,
                               **({"cancelled": True} if cancelled else {})}
                        continue
                    # Read BEFORE _end_response puts the flags down.
                    unterminated = (self._response_audio_seen
                                    and not self._response_audio_closed)
                    # Record-only (see _done_info). Deliberately kept out of
                    # _retry_verdict below: a reply the cap cut short is a
                    # complete delivery of a shortened line, and re-asking
                    # for it would speak the line a second time.
                    info = self._done_info(ev)
                    if cancelled:
                        # The reply we cancelled, ending at last - after the
                        # participant's next commit, as often as not. Its name
                        # remembers the cancel when the per-commit flag has
                        # forgotten it: never a truncation.
                        self._cancelled_by_us = True
                    verdict = self._retry_verdict(
                        "truncated" if self._truncated(unterminated) else None)
                    retried = self._retry_in_flight
                    undelivered = (None if cancelled
                                   else self._undelivered("empty_done", info))
                    self._end_response()
                    self._cancelled_by_us = False
                    if cancelled:
                        verdict["cancelled"] = True
                    if undelivered:
                        verdict["undelivered"] = undelivered
                    # The reply's own name, where the gateway gives one, so a
                    # pump holding a latch on a DIFFERENT reply can tell this
                    # done from that one's (see _pump_member's refused hold).
                    info["response_id"] = rid
                    if verdict.get("retryable"):
                        # Not yet. Held for AUDIO_RETRY_QUIET_S and yielded by
                        # _deferral_verdict when the window has settled it.
                        now = time.time()
                        self._deferred = {
                            "verdict": verdict, "retried": retried,
                            "unterminated": unterminated, "since": now,
                            "quiet_until": now + AUDIO_RETRY_QUIET_S,
                            "info": info,
                        }
                        continue
                    yield {"type": "response_done",
                           "audio_unterminated": unterminated,
                           "retried": retried, **verdict, **info}

                elif etype == "response.function_call_arguments.done":
                    self._response_called = True
                    yield {
                        "type": "tool_call",
                        "name": ev.get("name"),
                        "call_id": ev.get("call_id"),
                        "arguments": ev.get("arguments"),
                    }

                elif etype == "error":
                    err = ev.get("error")
                    err = err if isinstance(err, dict) else {}
                    code = str(err.get("code") or "")
                    param = str(err.get("param") or "")
                    owner = None
                    if self.track_items:
                        try:
                            owner = self._memory_error_owner(ev, err)
                        except Exception:  # noqa: BLE001
                            # A fault in the bookkeeping must not send one of
                            # our own refusals down the general path below
                            # (where it would end the reply streaming now):
                            # our event_id prefix alone still says it is
                            # ours, and nothing more is done about it.
                            eid = str(err.get("event_id") or ev.get("event_id") or "")
                            owner = ({"answered": True}
                                     if eid.startswith(_MEMORY_EID) else None)
                    if owner is not None:
                        # The gateway refused one of the memory frames
                        # (pipeline 2026-10-01a). Not a fault of any reply:
                        # handled HERE, before everything below, so it never
                        # puts down the flags of the reply streaming now,
                        # never closes that turn as interrupted, never reaches
                        # the fatal voice path or the member pump's
                        # voice_error, and never reaches the page. A frame
                        # that had already had its answer gets nothing more
                        # done about it (`already_answered`): a recovery for
                        # it is how review put the heard words back twice.
                        self.memory_errors += 1
                        if owner.get("answered"):
                            recovery = {"recovery": "already_answered"}
                        else:
                            try:
                                recovery = await self._recover_memory_error(
                                    owner, param)
                            except Exception as exc:  # noqa: BLE001
                                recovery = {"recovery": f"internal: {exc!r}"}
                        yield {"type": "memory_op_error", "op": owner.get("op"),
                               "item_id": owner.get("item_id"),
                               "response_id": owner.get("response_id"),
                               "code": code, "param": param,
                               "message": str(err.get("message") or err),
                               "context": owner.get("context") or {},
                               "recovery": None, **recovery}
                        while self._memory_outbox:
                            yield self._memory_outbox.pop(0)
                        continue
                    if (code == "response_cancel_not_active"
                            and self._unnamed_cancel
                            and self._discard_next_created):
                        # cancel_unheard_reply's cancel of a reply that had no
                        # name yet arrived before the gateway had started it.
                        # Expected, and not a fault of any reply: nothing is
                        # ended here and nothing reaches the page. The reply
                        # the gateway creates next is cancelled once named
                        # (the response.created branch above), and its
                        # cancelled_output summary says so (`recancelled`).
                        self._recancel_on_created = True
                        continue

                    if (code == "response_cancel_not_active"
                            and (not self._response_active
                                 # The cancel retry_response / replay_input
                                 # lead with, refused before the retry's
                                 # reply began: after a reply that ended
                                 # empty there is nothing left to cancel.
                                 # Taken as a failure it put the retry's
                                 # flags down and an `error` on the page.
                                 or (self._retry_in_flight
                                     and not self._response_saw_output))):
                        # A cancel that found nothing to cancel, with no reply
                        # of ours in flight: the unconditional cancel_response()
                        # _enter sends on a fresh session at an interaction
                        # boundary (S2A i1 -> i2) is the case seen live. Nothing
                        # was lost, so it is recorded (voice_error) and never
                        # reaches the page: relayed as `error` it painted
                        # "Something went wrong. Please try again." and set the
                        # page's serverStatedFailure, which makes the next
                        # ordinary socket drop the fatal kind.
                        yield {"type": "error", "message": str(ev.get("error")),
                               "benign": True, "transient": True,
                               "recoverable": True}
                        continue

                    if code == "input_audio_buffer_commit_empty" and self._commit_tags:
                        # A commit the gateway refused never becomes an item,
                        # and the gateway answers commits in order, so the
                        # refused one is the oldest still waiting. Its tag must
                        # not be handed to the next commit's item.
                        self._commit_tags.pop(0)

                    if code == "conversation_already_has_active_response":
                        # Not a fault, and above all not the end of a reply.
                        # Both families start a response off the commit alone,
                        # so commit_turn()'s response.create — belt and braces
                        # on a bridge that has been inconsistent about this —
                        # arrives a beat late and is refused. The reply named in
                        # the refusal is the one already streaming and is fine.
                        # Treated as a loss it was actively harmful: seen live
                        # on gpt-realtime-2.1 mid-reply, it would have called
                        # the turn abandoned, closed it out as interrupted, and
                        # filed the second half of the sentence under the next
                        # turn.
                        yield {
                            "type": "error",
                            "transient": True,
                            "message": (
                                "the gateway had already started this reply; "
                                "the extra response.create was refused"
                            ),
                        }
                        continue

                    if code == "invalid_value" and "voice" in param:
                        # Fatal, and fatal on purpose. This is the gateway
                        # saying it threw the WHOLE session.update away: no
                        # session.updated follows, so the character brief never
                        # landed and the actor is about to play the gateway's
                        # stock assistant — fluently, in a healthy-looking
                        # session, for a whole encounter. A persona that never
                        # arrived must not be survivable, so the session is
                        # ended here rather than allowed to sound fine. The
                        # close is marked as ours (see close/_closing) because
                        # the sentence below is the explanation and a second,
                        # vaguer one behind it would only bury it.
                        self._end_response()
                        yield {
                            "type": "error",
                            "fatal": True,
                            "message": (
                                f"the gateway rejected the voice for "
                                f"{self.model}: {err.get('message') or err}. "
                                "It discarded the character brief with it, so "
                                "this session was closed rather than run as a "
                                "stock assistant."
                            ),
                        }
                        await self.close()
                        return

                    # An errored response never reaches response.done either, so
                    # clear the auto-fire latch here too (see cancel_response).
                    # Read whether anything was spoken BEFORE _end_response
                    # zeroes that flag, or the rescue below can never fire.
                    partial = self._response_saw_output
                    if self.track_items and self._response_created_id:
                        # Nor is it open any more for the memory operations
                        # waiting on this member (_busy).
                        self._open_replies.pop(self._response_created_id, None)
                    self._end_response()
                    if partial:
                        # The third way the gateway abandons a reply mid-
                        # sentence, and the one the stall and close paths did
                        # not cover. Without a response_done the runner never
                        # finalises this turn, so the words already spoken stay
                        # in its buffer and are glued onto the front of
                        # whatever this character says next: one assistant_turn
                        # holding two separate replies under one stage
                        # direction. Verified before this line existed: deltas
                        # "Turn one words." / error / "Turn two words." /
                        # response.done produced a single assistant_turn
                        # reading "Turn one words.Turn two words.".
                        yield {"type": "response_done", "interrupted": True}
                    yield {"type": "error", "message": str(ev.get("error"))}
        except websockets.ConnectionClosedOK as exc:
            # A clean 1000/1001/1005 is not a conclusion. It is what a bridge
            # recycling a connection, a session hitting its duration limit, or
            # a polite quota cut-off looks like, and it used to end this
            # iterator with no event of any kind: the character simply stopped
            # answering, no voice_error, no frame on the participant's screen,
            # nothing in the record to distinguish it from an encounter that
            # ran out of things to say. Report it like any other loss.
            closing = f"realtime session closed by gateway: {exc}"
        except websockets.ConnectionClosedError as exc:
            closing = f"realtime connection lost: {exc}"
        except Exception as exc:  # noqa: BLE001 — deliberate: see the docstring
            # The module docstring promises events() never ends without saying
            # so, and before this handler that promise held only for the two
            # close exceptions: anything else propagated past the trailing
            # yields (they sit after the try, so an exception skips them),
            # leaving _pump and _model_to_client unguarded, tripping run()'s
            # finally, and dropping the participant with no voice_error in the
            # record to explain it. Reported like any other loss instead; repr
            # keeps the exception type, so a bug in here is still diagnosable.
            # CancelledError and GeneratorExit are BaseException and are
            # deliberately NOT caught: a consumer that walked away must not be
            # answered, and a yield during GeneratorExit is an error.
            closing = f"realtime session failed: {exc!r}"
        finally:
            # Whatever ended the loop — a close, an unexpected raise, or the
            # consumer abandoning this generator — no in-flight latch may
            # outlive it. Nothing is yielded from here: a yield during
            # GeneratorExit is an error, and a dead session's flags matter more
            # than its last words.
            partial = self._response_saw_output
            deferred, self._deferred = self._deferred, None
            self._end_response()
            # Nobody is reading the socket from here on, so an ack can no
            # longer be seen: update_instructions must go back to answering
            # None rather than False. Cleared in the finally so it is also
            # cleared on the fatal-voice return above and on a consumer that
            # simply walks away.
            self._events_running = False
            # Only if it is still ours: a pump respawned on this session
            # (_respawn_member_pumps) may already be iterating a new events().
            try:
                if self._events_task is asyncio.current_task():
                    self._events_task = None
            except RuntimeError:     # finalised with no loop running
                self._events_task = None

        if self._closing:
            # We closed this socket ourselves (a character switch closes the
            # outgoing session on purpose, and so does the end of the
            # encounter). That is an ordinary end of the pump, and reporting it
            # would put a spurious error in the record and on the
            # participant's screen at every interaction boundary. It also must
            # not close out the abandoned turn: by now the runner has already
            # moved on to the next character, and the finalise would file the
            # old character's words under the new one.
            return
        if deferred is not None:
            # A truncation verdict was being held when the socket went: the
            # head the participant heard is still a turn to close, and there
            # is nothing left to retry it on.
            yield {"type": "response_done",
                   "audio_unterminated": deferred["unterminated"],
                   "retried": deferred["retried"], **deferred["verdict"],
                   "retryable": False, "not_retryable_why": "closing"}
        if partial:
            # The socket died mid-reply. Those words reached the participant
            # and their audio is in the assistant WAV, so dropping the text
            # here would leave the two halves of the record disagreeing and
            # this turn's stage direction paired with nothing — the same
            # failure the barge-in path finalises to avoid.
            yield {"type": "response_done", "interrupted": True}
            # Said in the message as well as in the flag. The runner does read
            # the flag now (see the module docstring), so this is no longer the
            # only trace of the truncation — but it is the one that travels with
            # the reason the socket died, which the flag on the turn cannot
            # carry.
            closing += " — a reply was cut off mid-sentence"
        # Recoverable from the runner's point of view: a 1:1 runner rebuilds
        # the session (see _reconnect_after_gateway_close) and only says
        # `error` to the participant when it cannot.
        yield {"type": "error", "recoverable": True, "message": closing}

    async def close(self) -> None:
        # Set before the await so events(), which can only wake after it, sees
        # an intentional teardown rather than reporting a gateway failure.
        self._closing = True
        if self.ws:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
