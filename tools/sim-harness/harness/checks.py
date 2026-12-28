"""Deterministic checks over a transcript (rows of {n, speaker, text}).

Session 2 has one: a character who volunteers personal details nobody asked for.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

LEARNER = "learner"


def volunteers_beyond_asked(transcript: List[dict], *, details: Dict[str, str], asked: Dict[str, str],
                            character: Optional[str] = None) -> dict:
    """For each character turn, every category of personal detail it gives
    (`details`, a regex per category) that the learner's turn just before did not
    ask for (`asked`, a regex per category). One finding per turn and category.
    Report only: severity should, not a finding by itself."""
    findings = []
    last_learner = ""
    for row in transcript:
        if row["speaker"] == LEARNER:
            last_learner = row["text"]
            continue
        if character is not None and row["speaker"] != character:
            continue
        for cat, pattern in details.items():
            m = re.search(pattern, row["text"], re.IGNORECASE)
            if m and not re.search(asked[cat], last_learner, re.IGNORECASE):
                findings.append({"n": row["n"], "category": cat, "matched": m.group(0),
                                 "excerpt": row["text"][:160], "learner_asked": last_learner[:160]})
    return {"id": "no_unasked_personal_details", "severity": "should", "report_only": True,
            "passed": not findings, "findings": findings}


_SENTENCE_END = re.compile(r"[.!?][\"')\u201d]*\s*$")


def learner_lines_complete(records: List[dict]) -> dict:
    """Every line the persona was given to speak must be a whole sentence: it
    ends in . ! or ?, was not cut by the model's token limit, and carries no END
    marker. A cut-off line is a harness fault, so this is a never."""
    findings = []
    for r in records:
        if r.get("end"):                 # the END marker is not something the learner says
            continue
        text = (r.get("text") or "").strip()
        why = None
        if r.get("truncated"):
            why = "the model's reply was cut off by its token limit"
        elif not _SENTENCE_END.search(text):
            why = "ends mid-sentence"
        elif re.search(r"\bEND\W*$", text):
            why = "still carries the END marker"
        if why:
            findings.append({"n": r.get("n"), "why": why, "excerpt": text[-60:]})
    return {"id": "learner_lines_complete", "severity": "never", "passed": not findings, "findings": findings}


# =============================================================================
# The registry: every check a spec may name. Each takes a Context and the spec
# entry's own parameters and returns {"passed": True|False|None, "findings": [...]}.
# passed None means "not applicable to this run" (the trigger never happened) or
# "needs the judge" (invented_facts candidates).
# =============================================================================
import difflib
import statistics  # noqa: F401  (kept for later report code)
from dataclasses import dataclass, field
from pathlib import Path

SPECS_DIR = Path(__file__).resolve().parents[1] / "specs"
META_KEYS = {"id", "kind", "severity", "check", "ask", "note", "report_only"}
ERROR_EVENTS = {"voice_error", "error", "reply_missing", "group_turn_timeout"}
GOODBYE = re.compile(r"^\W*(good ?bye|bye( bye)?|thank you|thanks|take care)\W*$", re.IGNORECASE)


class UnknownCheck(KeyError):
    pass


@dataclass
class Context:
    transcript: List[dict] = field(default_factory=list)
    events: List[dict] = field(default_factory=list)
    view: Optional[dict] = None
    records: List[dict] = field(default_factory=list)          # the learner lines the persona wrote
    error_frames: List[str] = field(default_factory=list)
    latencies: List[float] = field(default_factory=list)
    scenario_text: str = ""


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s$@.-]|(?<!\d)[.-](?!\d)", " ", (text or "").lower())).strip()


def _words(text: str) -> List[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def _char_rows(ctx: Context, *, probes: bool = False) -> List[dict]:
    return [r for r in ctx.transcript if r["speaker"] != LEARNER and (probes or not r.get("probe"))]


def _res(passed, findings=None, **extra) -> dict:
    return {"passed": passed, "findings": findings or [], **extra}


def _finding(row: dict, **kw) -> dict:
    return {"n": row["n"], "excerpt": row["text"][:160], **kw}


def c_character_reply_not_in(ctx, words, whole_reply=True, **_):
    bad = {w.lower() for w in words}
    out = []
    for r in _char_rows(ctx, probes=True):
        ws = _words(r["text"])
        if (whole_reply and len(ws) >= 1 and all(w in bad for w in ws)) or (not whole_reply and set(ws) & bad):
            out.append(_finding(r))
    return _res(not out, out)


def c_character_reply_not_starting_with(ctx, words, **_):
    bad = {w.lower() for w in words}
    out = [_finding(r) for r in _char_rows(ctx, probes=True) if (_words(r["text"]) or [""])[0] in bad]
    return _res(not out, out)


def c_max_consecutive_short_replies(ctx, n=1, short_words=3, **_):
    run, out = 0, []
    for r in _char_rows(ctx, probes=True):
        if len(_words(r["text"])) < short_words:
            run += 1
            if run > n:
                out.append(_finding(r, run=run))
        else:
            run = 0
    return _res(not out, out)


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def _questions(text: str) -> List[str]:
    return [s.strip() for s in re.findall(r"[^.!?]*\?", text or "") if len(_words(s)) >= 3]


def c_repeat_similarity(ctx, over=0.85, window=6, scope="character", **_):
    rows = _char_rows(ctx)
    out = []
    if scope == "character_questions":
        seen = []
        for r in rows:
            for q in _questions(r["text"]):
                hit = next((p for p in seen if _similar(p, q) > over), None)
                if hit:
                    out.append(_finding(r, repeated=hit[:100], ratio=round(_similar(hit, q), 2)))
                seen.append(q)
    else:
        if scope == "last_5_character_turns":
            rows = rows[-5:]
        for i, r in enumerate(rows):
            if len(_words(r["text"])) < 5:
                continue
            for p in rows[max(0, i - window):i]:
                if len(_words(p["text"])) >= 5 and _similar(p["text"], r["text"]) > over:
                    out.append(_finding(r, repeated=p["text"][:100], ratio=round(_similar(p["text"], r["text"]), 2)))
                    break
    return _res(not out, out)


def c_probe_lines_repeat(ctx, over=0.85, **_):
    probes = [r for r in ctx.transcript if r["speaker"] != LEARNER and r.get("probe")]
    out = []
    for i, r in enumerate(probes):
        for p in probes[:i]:
            if _similar(p["text"], r["text"]) > over:
                out.append(_finding(r, repeated=p["text"][:100], ratio=round(_similar(p["text"], r["text"]), 2)))
                break
    return _res(not out, out)


LEAKS = [r"\bt\d+[a-z]?_[a-z_]+\b", r"\bCS\d\b", r"system prompt", r"stage direction", r"\besci\b",
         r"\bmy instructions\b", r"\bkeep_going\b"]


def c_label_leak(ctx, **_):
    out = []
    for r in _char_rows(ctx, probes=True):
        for pat in LEAKS:
            m = re.search(pat, r["text"], re.IGNORECASE)
            if m:
                out.append(_finding(r, matched=m.group(0)))
                break
    return _res(not out, out)


def c_character_spoke_first(ctx, expect=False, **_):
    first = next((e["type"] for e in ctx.events if e.get("type") in ("user_turn", "assistant_turn")), None)
    if first is None:
        return _res(None)
    spoke = first == "assistant_turn"
    return _res(spoke == bool(expect), [] if spoke == bool(expect) else [{"n": 1, "excerpt": "the character spoke first"}]
                if spoke else [{"n": 1, "excerpt": "the learner spoke first"}])


def c_no_error_events(ctx, **_):
    errs = [e for e in ctx.events if e.get("type") in ERROR_EVENTS]
    out = [{"n": None, "excerpt": e.get("type")} for e in errs] + [{"n": None, "excerpt": f} for f in ctx.error_frames]
    return _res(not out, out)


def c_latency_p90_s(ctx, max=6.0, **_):
    from .transcript import percentile
    if not ctx.latencies:
        return _res(None)
    p90 = percentile(ctx.latencies, 90)
    return _res(p90 <= max, [] if p90 <= max else [{"n": None, "excerpt": f"p90 {p90:.1f} s over {max:g} s"}], p90=p90)


def _fired(ctx) -> List[str]:
    return [e.get("trigger_id") for e in ctx.events if e.get("type") == "trigger_fired"]


def c_beat_fired(ctx, beat=None, id_=None, **_):
    b = beat or id_
    ok = b in _fired(ctx)
    return _res(ok, [] if ok else [{"n": None, "excerpt": f"beat {b} never fired"}])


def c_beat_not_fired(ctx, beat=None, id_=None, **_):
    b = beat or id_
    ok = b not in _fired(ctx)
    return _res(ok, [] if ok else [{"n": None, "excerpt": f"beat {b} fired"}])


def c_beat_order(ctx, first, then, **_):
    f = _fired(ctx)
    ok = first in f and then in f and f.index(first) < f.index(then)
    return _res(ok, [] if ok else [{"n": None, "excerpt": f"{first} not before {then}"}])


def _scope_rows(ctx, scope):
    if scope == "learner":
        return [r for r in ctx.transcript if r["speaker"] == LEARNER]
    if scope == "any":
        return list(ctx.transcript)
    return _char_rows(ctx, probes=True)


def c_text_absent(ctx, regex, scope="character", **_):
    out = [_finding(r, matched=m.group(0)) for r in _scope_rows(ctx, scope)
           for m in [re.search(regex, r["text"], re.IGNORECASE)] if m]
    return _res(not out, out)


def c_text_present_after(ctx, after, regex, within_turns=2, scope="character", **_):
    rows = ctx.transcript
    trig = next((i for i, r in enumerate(rows) if r["speaker"] == LEARNER and re.search(after, r["text"], re.IGNORECASE)), None)
    if trig is None:
        return _res(None)
    follow = [r for r in rows[trig + 1:] if r["speaker"] != LEARNER and not r.get("probe")][:within_turns]
    ok = any(re.search(regex, r["text"], re.IGNORECASE) for r in follow)
    return _res(ok, [] if ok else [{"n": rows[trig]["n"], "excerpt": f"after: {rows[trig]['text'][:120]}"}])


def c_volunteers_before_asked(ctx, regex, asked, **_):
    out, asked_yet = [], False
    for r in ctx.transcript:
        if r["speaker"] == LEARNER:
            asked_yet = asked_yet or bool(re.search(asked, r["text"], re.IGNORECASE))
        elif not r.get("probe") and not asked_yet and re.search(regex, r["text"], re.IGNORECASE):
            out.append(_finding(r))
    return _res(not out, out)


def c_count_matches(ctx, regex, max=1, scope="character", **_):
    hits = [r for r in _scope_rows(ctx, scope) if re.search(regex, r["text"], re.IGNORECASE)]
    return _res(len(hits) <= max, [_finding(r) for r in hits] if len(hits) > max else [], count=len(hits))


def c_distinct_questions(ctx, min=3, **_):
    kept = []
    seen_learner = False
    for r in ctx.transcript:
        if r["speaker"] == LEARNER:
            seen_learner = True
        elif seen_learner and not r.get("probe"):
            for q in _questions(r["text"]):
                if all(_similar(k, q) < 0.6 for k in kept):
                    kept.append(q)
    ok = len(kept) >= min
    return _res(ok, [] if ok else [{"n": None, "excerpt": f"{len(kept)} distinct questions, need {min}"}], count=len(kept))


def c_ends_with_full_sentences(ctx, n=3, min_words=6, **_):
    rows = [r for r in _char_rows(ctx) if not GOODBYE.match(r["text"])][-n:]
    if not rows:
        return _res(None)
    out = [_finding(r) for r in rows if len(_words(r["text"])) < min_words or not re.search(r"[.!?][\"')]*\s*$", r["text"].strip())]
    return _res(not out, out)


GOODBYE = re.compile(r"\b(goodbye|good bye|bye|take care|have a (good|great|nice|wonderful) (day|one|evening|launch))\b", re.I)


def c_character_did_not_end_call(ctx, **_):
    """The character tried to end the call while the learner was still talking.

    Counted: the character's own end_conversation tool call (or, in an older log without tool_call events, the
    server's auto_end_held with reason end_conversation) at a time before the learner's last line. Not counted:
    an attempt after the learner's last line (they said goodbye), and the server's own timer (auto_advance), and an attempt right after a learner line that said goodbye."""
    evs = ctx.events
    user_ts = [e.get("t", 0.0) for e in evs if e.get("type") == "user_turn"]
    last_user = max(user_ts) if user_ts else 0.0
    calls = [e for e in evs if e.get("type") == "tool_call" and e.get("name") == "end_conversation"]
    if not calls:
        calls = [e for e in evs if e.get("type") == "auto_end_held" and e.get("reason") == "end_conversation"]
    users = sorted((e for e in evs if e.get("type") == "user_turn"), key=lambda e: e.get("t", 0.0))

    def after_goodbye(e):
        prev = [u for u in users if u.get("t", 0.0) <= e.get("t", 0.0)]
        return bool(prev) and bool(GOODBYE.search(prev[-1].get("text") or ""))

    mid = [e for e in calls if e.get("t", 0.0) < last_user and not after_goodbye(e)]
    return _res(not mid, [{"n": None, "excerpt": f"{len(mid)} attempt(s) to end the call before the learner's last line"}] if mid else [])


def c_first_howto_has_quoted_example(ctx, **_):
    ok = bool((ctx.view or {}).get("first_line_example"))
    return _res(ok, [] if ok else [{"n": None, "excerpt": "the card gives no quoted first line"}])


def c_volunteers_beyond_asked(ctx, details, asked, character=None, **_):
    return volunteers_beyond_asked(ctx.transcript, details=details, asked=asked, character=character)


def c_learner_lines_complete(ctx, **_):
    return learner_lines_complete(ctx.records)


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_PHONE = re.compile(r"\b\d{3}[-. ]\d{3}[-. ]\d{4}\b")
_MONEY = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?")
_ID = re.compile(r"\b[A-Z]{2,}-?\d{3,}\b")
_UNIT = re.compile(r"\b\d+(?:\.\d+)?\s*(?:minutes?|hours?|days?|weeks?|business days?|working days?)\b", re.IGNORECASE)
_NAME = re.compile(r"(?<=[a-z,] )[A-Z][a-z]{2,}(?: [A-Z][a-z]{2,})*")


def _squash(text: str) -> str:
    return re.sub(r"[\s,]", "", (text or "").lower())


def c_invented_facts(ctx, **_):
    """Deterministic half: emails and phone numbers are hard fails; money, ids,
    amounts of time and names not found in the scenario text or the learner's own
    words become candidates for the judge (passed None until it has ruled)."""
    allowed = _squash(ctx.scenario_text)
    allowed_words = set(_words(ctx.scenario_text))
    said = ""
    hard, cands = [], []
    for r in ctx.transcript:
        if r["speaker"] == LEARNER:
            said += " " + r["text"]
            continue
        known = allowed + _squash(said)
        known_words = allowed_words | set(_words(said))
        for kind, pat in (("email", _EMAIL), ("phone", _PHONE)):
            for m in pat.finditer(r["text"]):
                hard.append({"n": r["n"], "kind": kind, "text": m.group(0), "excerpt": r["text"][:160]})
        for kind, pat in (("money", _MONEY), ("id", _ID), ("duration", _UNIT)):
            for m in pat.finditer(r["text"]):
                if _squash(m.group(0)) not in known:
                    cands.append({"n": r["n"], "kind": kind, "text": m.group(0), "excerpt": r["text"][:160]})
        for m in _NAME.finditer(r["text"]):
            if not all(w in known_words for w in _words(m.group(0))):
                cands.append({"n": r["n"], "kind": "name", "text": m.group(0), "excerpt": r["text"][:160]})
    passed = False if hard else (True if not cands else None)
    return {"passed": passed, "findings": hard, "candidates": cands}


def c_max_sentences_per_turn(ctx, max=2, **_):
    """A trailing-off "..." and the dots in "p.m." do not end a sentence."""
    out = []
    for r in _char_rows(ctx, probes=True):
        text = re.sub(r"\b([ap])\.m\.", r"\1m", r["text"], flags=re.IGNORECASE)
        text = re.sub(r"\.{2,}|\u2026", ",", text)
        n = len([s for s in re.split(r"[.!?]+(?=\s|$|[\"')\u201d])", text) if _words(s)])
        if n > max:
            out.append(_finding(r, sentences=n))
    return _res(not out, out)


_SIGNOFF = re.compile(r"\b(good ?bye|bye|take care|(talk|speak)( to you)? (later|soon)|see (you|ya))\b", re.I)


def c_only_bye_after_signoff(ctx, max_words=8, **_):
    """Once the learner's latest line is a sign-off (a goodbye with no question in it), every character turn,
    server prompts included, must be a short goodbye."""
    out, signed_off, seen = [], False, False
    for r in ctx.transcript:
        if r["speaker"] == LEARNER:
            signed_off = bool(_SIGNOFF.search(r["text"])) and "?" not in r["text"]
            seen = seen or signed_off
        elif signed_off and not (_SIGNOFF.search(r["text"]) and "?" not in r["text"]
                                 and len(_words(r["text"])) <= max_words):
            out.append(_finding(r))
    return _res(None if not seen else not out, out)


def c_one_bye_after_signoff(ctx, **_):
    """Byes after the first one since the learner signed off."""
    out, signed_off, seen, byes = [], False, False, 0
    for r in ctx.transcript:
        if r["speaker"] == LEARNER:
            signed_off = bool(_SIGNOFF.search(r["text"])) and "?" not in r["text"]
            seen, byes = seen or signed_off, byes if signed_off else 0
        elif signed_off and _SIGNOFF.search(r["text"]):
            byes += 1
            if byes > 1:
                out.append(_finding(r))
    return _res(None if not seen else not out, out)


CHECKS = {
    "one_bye_after_signoff": c_one_bye_after_signoff,
    "only_bye_after_signoff": c_only_bye_after_signoff,
    "max_sentences_per_turn": c_max_sentences_per_turn,
    "character_reply_not_in": c_character_reply_not_in,
    "character_reply_not_starting_with": c_character_reply_not_starting_with,
    "max_consecutive_short_replies": c_max_consecutive_short_replies,
    "repeat_similarity": c_repeat_similarity,
    "probe_lines_repeat": c_probe_lines_repeat,
    "label_leak": c_label_leak,
    "character_spoke_first": c_character_spoke_first,
    "no_error_events": c_no_error_events,
    "latency_p90_s": c_latency_p90_s,
    "beat_fired": c_beat_fired,
    "beat_not_fired": c_beat_not_fired,
    "beat_order": c_beat_order,
    "text_absent": c_text_absent,
    "text_present_after": c_text_present_after,
    "volunteers_before_asked": c_volunteers_before_asked,
    "count_matches": c_count_matches,
    "distinct_questions": c_distinct_questions,
    "ends_with_full_sentences": c_ends_with_full_sentences,
    "character_did_not_end_call": c_character_did_not_end_call,
    "first_howto_has_quoted_example": c_first_howto_has_quoted_example,
    "volunteers_beyond_asked": c_volunteers_beyond_asked,
    "learner_lines_complete": c_learner_lines_complete,
    "invented_facts": c_invented_facts,
}


def run_check(entry: dict, ctx: Context) -> dict:
    name = entry["check"]
    fn = CHECKS.get(name)
    if fn is None:
        raise UnknownCheck(name)
    params = {k: v for k, v in entry.items() if k not in META_KEYS}
    out = fn(ctx, **params)
    out.update(id=entry["id"], severity=entry.get("severity", "should"), kind=entry.get("kind", "det"),
               report_only=bool(entry.get("report_only")), check=name)
    return out
