"""A turn-level participant over the page's own protocol.

tools/sim/driver.py (vendored, unchanged) plays a fixed step list and never
records what the character said. This one sends a line, waits for the character
to finish speaking, hands the persona the reply, sends the next line, and ends
the encounter the way the page's End control does: an `advance_interaction`
frame, not a closed socket.

It reuses the vendored driver's entry (open_test_door, the socket URL, the page's
audio settings frame) and mirrors its playback acks, because the server's floor
and probe clocks run off playback.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

END = "END"
CHUNK = 3200                     # 100 ms of 16 kHz s16le, the page's flush size
BYTES_PER_S = 32000
SILENCE = b"\x00" * CHUNK
SETTLE_AFTER_PLAY_S = 1.5        # the vendored driver's rule for "the reply is over"
TEXT_GRACE_S = 2.0


class _RealClock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, dt: float) -> None:
        await asyncio.sleep(dt)


@dataclass
class Reply:
    text: str
    agent: Optional[str]
    turn: Optional[int]
    interrupted: bool
    started_at: float
    done_at: float


@dataclass
class ConversationResult:
    turns: List[dict] = field(default_factory=list)
    ended_by: str = ""
    completed: bool = False


class TurnSession:
    def __init__(self, ws, *, clock=None, reply_timeout: float = 45.0):
        self._ws = ws
        self.clock = clock or _RealClock()
        self.reply_timeout = reply_timeout
        self.session_id: Optional[str] = None
        self.error_frames: List[str] = []
        self.heard: List[str] = []
        self.frames: List[dict] = []
        self.encounter_complete = False
        self.floor_held: Optional[float] = None
        self.speech_count = 0
        self._cursor = 0.0
        self._turn: Optional[int] = None
        self._acked: set = set()
        self._ends: dict = {}
        self._tasks: list = []
        self._reset_reply()

    # ---- frames ------------------------------------------------------------
    def _reset_reply(self) -> None:
        self._texts: List[str] = []
        self._agent: Optional[str] = None
        self._reply_turn: Optional[int] = None
        self._started = False
        self._done = False
        self._done_at = 0.0
        self._started_at = 0.0
        self._interrupted = False

    def handle_frame(self, msg) -> None:
        now = self.clock.now()
        if isinstance(msg, (bytes, bytearray)):
            start = max(now, self._cursor)
            self._cursor = start + len(msg) / BYTES_PER_S
            t = self._turn
            if t is not None and ("s", t) not in self._acked:
                self._acked.add(("s", t))
                self._schedule(self._ack_at(start, {"type": "playback", "phase": "start", "turn": t}))
            return
        m = json.loads(msg) if isinstance(msg, str) else msg
        ty = m.get("type")
        self.frames.append({"t": now, "type": ty})
        if ty == "session":
            self.session_id = m.get("session_id")
        elif ty == "user_transcript" and m.get("final"):
            self.heard.append(m.get("text", ""))
        elif ty == "assistant_started":
            self._turn = m.get("turn")
            self._started, self._started_at = True, now
            self._agent, self._reply_turn = m.get("agent_name"), m.get("turn")
        elif ty == "assistant_text_final":
            self._texts.append(m.get("text", ""))
        elif ty == "assistant_interrupted":
            self._interrupted = True
            self._cursor = now
            for t, task in list(self._ends.items()):
                if not task.done():
                    task.cancel()
                    self._schedule(self._send_json({"type": "playback", "phase": "end", "turn": t,
                                                    "interrupted": True, "lag_s": 0.0}))
                self._ends.pop(t, None)
            if self._turn is not None and ("e", self._turn) not in self._acked:
                self._acked.add(("e", self._turn))
                self._schedule(self._send_json({"type": "playback", "phase": "end", "turn": self._turn,
                                                "interrupted": True, "lag_s": 0.0}))
            self._turn = None
        elif ty == "assistant_done":
            t = self._turn
            self._done, self._done_at = True, now
            if t is not None and ("e", t) not in self._acked:
                self._acked.add(("e", t))
                self._ends[t] = self._schedule(self._ack_at(
                    self._cursor, {"type": "playback", "phase": "end", "turn": t, "interrupted": False}))
            self._turn = None
        elif ty == "floor_held":
            self.floor_held = float(m.get("seconds_left") or 0)
        elif ty == "encounter_complete":
            self.encounter_complete = True
        elif ty == "error":
            self.error_frames.append(str(m.get("message", ""))[:200])

    def _schedule(self, coro):
        task = asyncio.ensure_future(coro)
        self._tasks.append(task)
        return task

    async def _send_json(self, obj: dict) -> None:
        await self._ws.send(json.dumps(obj))

    async def _ack_at(self, when: float, msg: dict) -> None:
        await self.clock.sleep(max(0.0, when - self.clock.now()))
        msg["lag_s"] = round(max(0.0, self.clock.now() - when), 3)
        await self._send_json(msg)

    async def pump(self) -> None:
        """Read the socket until it closes, handing each frame to handle_frame."""
        async for msg in self._ws:
            self.handle_frame(msg)

    # ---- actions -----------------------------------------------------------
    async def start(self, timeout: float = 60.0) -> None:
        await self._send_json({"type": "client_audio_settings", "settings": {
            "sampleRate": 48000, "channelCount": 1, "echoCancellation": True,
            "noiseSuppression": True, "autoGainControl": True, "contextSampleRate": 48000}})
        deadline = self.clock.now() + timeout
        while self.session_id is None:
            if self.clock.now() > deadline:
                raise RuntimeError("no session frame from the server")
            await self.clock.sleep(0.1)

    async def _stream(self, pcm: bytes) -> None:
        nxt = self.clock.now()
        for off in range(0, len(pcm), CHUNK):
            await self._ws.send(pcm[off:off + CHUNK])
            nxt += CHUNK / BYTES_PER_S
            await self.clock.sleep(max(0.0, nxt - self.clock.now()))

    async def silence(self, seconds: float) -> None:
        end = self.clock.now() + seconds
        while self.clock.now() < end:
            await self._ws.send(SILENCE)
            await self.clock.sleep(0.1)

    async def speak(self, pcm: bytes) -> None:
        self._reset_reply()
        self.speech_count += 1
        await self._stream(pcm)

    async def wait_reply(self, *, timeout: Optional[float] = None) -> Optional[Reply]:
        """Keep the line open with silence until the character has spoken and its
        audio would have finished playing; None if it never answers in time."""
        deadline = self.clock.now() + (timeout if timeout is not None else self.reply_timeout)
        while True:
            now = self.clock.now()
            if (self._started and self._done and now >= self._cursor + SETTLE_AFTER_PLAY_S
                    and (self._texts or now >= self._done_at + TEXT_GRACE_S)):
                break
            if now > deadline:
                return None
            await self._ws.send(SILENCE)
            await self.clock.sleep(0.1)
        return Reply(text=" ".join(t.strip() for t in self._texts).strip(), agent=self._agent,
                     turn=self._reply_turn, interrupted=self._interrupted,
                     started_at=self._started_at, done_at=self._done_at)

    async def end(self, *, max_tries: int = 3, answer_wait: float = 8.0) -> bool:
        """Move on, as the page's End control does. The server holds this below the
        floor (floor_held, with seconds_left); wait it out and ask again."""
        for _ in range(max_tries):
            self.floor_held = None
            await self._send_json({"type": "advance_interaction"})
            deadline = self.clock.now() + answer_wait
            while self.clock.now() < deadline and not self.encounter_complete and self.floor_held is None:
                await self._ws.send(SILENCE)
                await self.clock.sleep(0.1)
            if self.encounter_complete:
                return True
            if self.floor_held is not None:
                await self.silence(self.floor_held + 1.0)
                if self.encounter_complete:
                    return True
        return self.encounter_complete

    async def close_tasks(self) -> None:
        for t in self._tasks:
            if not t.done():
                t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


async def run_conversation(session: TurnSession, source, synth: Callable[[str], bytes], *, max_turns: int,
                           pauses: List[float], max_silent_turns: int = 2,
                           max_wall_s: Optional[float] = None) -> ConversationResult:
    """Persona says a line, the character answers, repeat; then end the encounter."""
    result, history, silent = ConversationResult(), [], 0
    started = session.clock.now()
    for turn in range(1, max_turns + 1):
        if max_wall_s is not None and session.clock.now() - started >= max_wall_s:
            result.ended_by = "max_wall"
            break
        line = await source.next_line(history, turn)
        if line == END:
            result.ended_by = "persona"
            break
        await session.silence(pauses[turn - 1] if turn - 1 < len(pauses) else 1.0)
        pcm = synth(line)
        if inspect.isawaitable(pcm):          # a render in a thread, so the loop keeps running
            pcm = await pcm
        await session.speak(pcm)
        reply = await session.wait_reply()
        history.append({"speaker": "learner", "text": line})
        result.turns.append({"n": turn, "learner": line, "reply": reply.text if reply else None,
                             "agent": reply.agent if reply else None,
                             "interrupted": reply.interrupted if reply else False})
        if reply is None:
            silent += 1
            if silent >= max_silent_turns:
                result.ended_by = "no_reply"
                break
        else:
            silent = 0
            history.append({"speaker": "character", "text": reply.text})
    else:
        result.ended_by = "max_turns"
    result.completed = await session.end()
    return result
