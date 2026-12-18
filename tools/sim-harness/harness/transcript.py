"""What a run said, from the events.jsonl the server writes."""
from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional


def read_events(path: Path) -> List[dict]:
    """Every parseable line; a torn last line (server killed mid-write) is skipped."""
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def build_transcript(events: List[dict]) -> List[dict]:
    """[{n, t, speaker, text, interrupted, probe}] in time order. The learner is
    'learner'; a character is its agent id. `probe` marks a turn the server started
    itself to prompt a silent learner (keep_going_probe), not a reply to anything."""
    rows, probing = [], False
    for ev in events:
        if ev.get("type") == "user_turn":
            probing = False
            rows.append({"t": ev.get("t", 0.0), "speaker": "learner", "text": ev.get("text", ""),
                         "interrupted": False, "probe": False})
        elif ev.get("type") == "keep_going_probe":
            probing = True
        elif ev.get("type") == "assistant_turn":
            rows.append({"t": ev.get("t", 0.0), "speaker": ev.get("agent_id") or "character",
                         "text": ev.get("text", ""), "interrupted": bool(ev.get("interrupted")),
                         "probe": probing})
    rows.sort(key=lambda r: r["t"])
    for n, row in enumerate(rows, 1):
        row["n"] = n
    return rows


def beats_fired(events: List[dict]) -> List[dict]:
    return [{"id": e["trigger_id"], "index": e.get("index"), "probing": bool(e.get("probing")),
             "t": e.get("t")} for e in events if e.get("type") == "trigger_fired"]


def _is_probe(e: dict) -> bool:
    # Only keep_going_probe is known to be unprompted. A trigger_fired with probing=True
    # can follow a learner turn (see the fixture in test_transcript), so it is not used.
    return e.get("type") == "keep_going_probe"


def reply_latencies(events: List[dict], *, include_probes: bool = False) -> List[float]:
    """Seconds from the learner's speech ending to the character's first audio played.

    A turn the server starts itself to prompt a silent learner (keep_going_probe) is not a reply to anything: its turn_timing repeats the
    last learner turn's vad_speech_end, so it would read as minutes. Those are skipped
    unless include_probes."""
    out, started_by_probe = [], False
    for e in events:
        if e.get("type") == "user_turn":
            started_by_probe = False
        elif _is_probe(e):
            started_by_probe = True
        elif e.get("type") == "turn_timing":
            a, b = e.get("vad_speech_end"), e.get("first_audio_played")
            if a is not None and b is not None and (include_probes or not started_by_probe):
                out.append(b - a)
    return out


def probe_turns(events: List[dict]) -> int:
    """How many turns the server started by itself to prompt a silent learner."""
    n, started_by_probe = 0, False
    for e in events:
        if e.get("type") == "user_turn":
            started_by_probe = False
        elif _is_probe(e):
            started_by_probe = True
        elif e.get("type") == "turn_timing" and started_by_probe:
            n += 1
    return n


def percentile(values: List[float], p: float) -> Optional[float]:
    if not values:
        return None
    xs = sorted(values)
    k = (len(xs) - 1) * p / 100.0
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)
