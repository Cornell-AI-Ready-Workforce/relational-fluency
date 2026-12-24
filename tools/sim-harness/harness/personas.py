"""Persona cards, the seeded plan, and where the learner's lines come from.

A persona sees only the participant card (harness/participant.py) plus its own
card. Its lines come from an LLM (LLMLines) or from a saved run (ReplayLines).
A seed fixes the plan: voice, speed, pauses, opening and which turns get a quirk.
The words the model writes are not reproducible (the gateway's models take no
seed), so every run saves its exact lines and --replay feeds those back.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
from pathlib import Path
from typing import List, Optional

import yaml

from . import bridge as bridgemod
from . import participant

END = "END"
DEFAULT_MODEL = "nto.gemini-3.5-flash-lite"


class PersonaError(RuntimeError):
    pass


def load_persona(pid: str, directory: Path, *, scenario: Optional[str] = None) -> dict:
    """personas/<scenario>/<pid>.yaml if the scenario brings its own card, else the shared one."""
    path = Path(directory) / f"{pid}.yaml"
    if scenario and (Path(directory) / scenario / f"{pid}.yaml").exists():
        path = Path(directory) / scenario / f"{pid}.yaml"
    if not path.exists():
        raise PersonaError(f"no persona card {path}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def plan_from_seed(card: dict, seed: int, *, turns: int) -> dict:
    """The seeded plan. Scheduled quirks (an aside or a question at a set point) go
    in first, each at a seeded turn inside its window; random quirks fill other turns."""
    rng = random.Random(f"{card['id']}:{int(seed)}")
    lo, hi = card["pause_s"]
    quirk_turns = {}
    scheduled = card.get("scheduled") or []
    for sch in scheduled:
        a, b = sch["window"]
        a, b = max(2, min(a, turns)), max(2, min(b, turns))
        free = [t for t in range(a, b + 1) if t not in quirk_turns] or [t for t in range(2, turns + 1) if t not in quirk_turns]
        if free:
            quirk_turns[rng.choice(free)] = sch["quirk"]
    scheduled_ids = {s["quirk"] for s in scheduled}
    ids = [q["id"] for q in card["quirks"] if q["id"] not in scheduled_ids]
    candidates = [t for t in range(2, turns + 1) if t not in quirk_turns]
    k = min(card.get("random_quirks", 3), len(candidates)) if ids else 0
    for t in sorted(rng.sample(candidates, k=k)):
        quirk_turns[t] = rng.choice(ids)
    return {
        "voice": rng.choice(card["voices"]),
        "rate": rng.randint(card["rate"][0], card["rate"][1]),
        "pauses": [round(rng.uniform(lo, hi), 2) for _ in range(turns)],
        "opener": rng.choice(card["openers"]),
        "quirk_turns": dict(sorted(quirk_turns.items())),
    }


def build_system_prompt(card: dict, view: dict) -> str:
    moves = "\n".join(f"- {m}" for m in card["moves"])
    nots = "\n".join(f"- {m}" for m in card["must_not"])
    chars = ", ".join(f"{c['name']} ({c['role']})" for c in view.get("characters", [])) or "the other person"
    return (
        f"You are playing the person described on this card, on a practice phone call. "
        f"You are the {view['role']}. The other person on the call is {chars}.\n\n"
        f"THE CARD YOU WERE GIVEN\n{participant.view_text(view)}\n\n"
        f"WHO YOU ARE ON THIS CALL\n{card['one_line'].strip()}\n\n"
        f"WHAT YOU DO\n{moves}\n\nWHAT YOU NEVER DO\n{nots}\n\n"
        f"HOW YOU SPEAK\n"
        f"- You are speaking out loud on the phone. Say one to three sentences, at most {card['max_words']} words, "
        f"in plain spoken English. No lists, no stage directions, no labels, no quotation marks.\n"
        f"- Write only your own next line. Never write the other person's words.\n"
        f"- You know only what is on your card and what the other person has said.\n"
        f"- When the call has reached its natural end and you have said goodbye, reply with exactly {END} and nothing else."
    )


_LABEL = re.compile(r"^\s*(?:[A-Z][A-Za-z]{1,20}|Learner|Caller|You|Me)\s*:\s+")
_DIRECTION = re.compile(r"^\s*[\(\[][^\)\]]{1,40}[\)\]]\s*")


def clean_line(raw: str, *, max_words: int) -> Optional[str]:
    text = (raw or "").strip()
    if not text:
        return None
    text = text.split("\n\n")[0].replace("\n", " ")
    text = _DIRECTION.sub("", text)
    text = _LABEL.sub("", text)
    text = text.replace("**", "").replace("*", "").strip().strip('"').strip("“”").strip()
    text = re.sub(r"\s+", " ", text)
    if not text:
        return None
    if len(text.split()) > max_words:
        sentences = re.findall(r"[^.!?]+[.!?]+|[^.!?]+$", text)
        kept, n = [], 0
        for s in sentences:
            w = len(s.split())
            if n + w > max_words and kept:
                break
            kept.append(s.strip())
            n += w
        text = " ".join(kept)
        text = " ".join(text.split()[:max_words])
    return text


_TRAILING_END = re.compile(r"(?:^|[\s.!?])END\W*$", re.IGNORECASE)


def split_end(raw: str):
    """(text before a trailing END marker, whether there was one). The model
    sometimes writes 'Goodbye. END' on one line; the marker is never spoken."""
    text = (raw or "").rstrip()
    if is_end(text):
        return "", True
    m = _TRAILING_END.search(text)
    if not m or not re.search(r"[.!?]\s*END\W*$|\n\s*END\W*$", text, re.IGNORECASE):
        return raw, False
    return text[:m.start()].rstrip() + (text[m.start():m.start() + 1] if text[m.start():m.start() + 1] in ".!?" else ""), True


def is_end(text: str) -> bool:
    return re.fullmatch(r"\W*end\W*", text or "", re.IGNORECASE) is not None


class LLMLines:
    """The learner's next line, written by the persona LLM through the bridge."""

    def __init__(self, bridge, card: dict, view: dict, plan: dict, *, model: str = DEFAULT_MODEL,
                 max_tokens: int = 300):
        self.bridge, self.card, self.view, self.plan = bridge, card, view, plan
        self.model, self.max_tokens = model, max_tokens
        self.system = build_system_prompt(card, view)
        self.records: List[dict] = []

    def _messages(self, history: List[dict], turn: int) -> List[dict]:
        opener = f"(The phone rings and you pick up. Start the call. {self.plan['opener']})"
        msgs = [{"role": "user", "content": opener}]
        for h in history:
            if h["speaker"] == "learner":
                msgs.append({"role": "assistant", "content": h["text"]})
            else:
                if msgs[-1]["role"] == "user":
                    msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + " " + h["text"]}
                else:
                    msgs.append({"role": "user", "content": h["text"]})
        if msgs[-1]["role"] == "assistant":
            msgs.append({"role": "user", "content": "(Silence on the line.)"})
        qid = self.plan["quirk_turns"].get(turn)
        if qid:
            note = next(q["text"] for q in self.card["quirks"] if q["id"] == qid)
            msgs[-1] = {"role": "user", "content": f"{msgs[-1]['content']}\n\n[Private note, not spoken: {note}]"}
        return msgs

    async def next_line(self, history: List[dict], turn: int) -> str:
        if self.records and self.records[-1].get("end_after"):
            return END                      # the last line already said goodbye
        msgs = self._messages(history, turn)
        tokens, attempts = self.max_tokens, 0
        while True:
            attempts += 1
            # In a thread: the gateway call takes seconds and must not stall the
            # audio stream and playback acks the event loop is running.
            r = await asyncio.to_thread(self.bridge.call, "complete", model=self.model,
                                        system=self.system, messages=msgs, max_tokens=tokens)
            raw = r.get("text", "")
            cut = r.get("stop_reason") == "max_tokens"
            body, end_after = split_end(raw)
            if is_end(raw):
                line, end = END, True
            else:
                line, end = clean_line(body, max_words=self.card["max_words"]), False
            if line and not (cut and attempts < 2):
                break
            if attempts >= 2:
                if not line:
                    raise PersonaError("the persona model returned no line twice")
                break
            tokens = self.max_tokens * 2
        self.records.append({
            "n": turn, "text": line, "end": end, "end_after": bool(end_after and not end),
            "truncated": bool(cut),
            "input_tokens": (r.get("usage") or {}).get("input_tokens"),
            "output_tokens": (r.get("usage") or {}).get("output_tokens"),
            "gateway_cost": bridgemod.parse_cost(r.get("headers") or {}),
            "model": self.model, "attempts": attempts,
        })
        return line


class ReplayLines:
    """The learner's lines from an earlier run, then END."""

    def __init__(self, lines: List[dict]):
        self.lines = [l for l in lines if not l.get("end")]
        self.records: List[dict] = []

    async def next_line(self, history: List[dict], turn: int) -> str:
        if turn - 1 < len(self.lines):
            rec = dict(self.lines[turn - 1], replay=True)
            body, had_end = split_end(rec["text"])
            if had_end and body:            # saved before the runner learned to strip it
                rec.update(text=body, legacy_end_stripped=True, end_after=True)
            self.records.append(rec)
            return rec["text"]
        return END


def save_lines(path: Path, *, persona: str, seed: int, plan: dict, model: str, records: List[dict],
               scenario: str) -> None:
    Path(path).write_text(json.dumps({"scenario": scenario, "persona": persona, "seed": seed,
                                      "model": model, "plan": plan, "lines": records}, indent=1),
                          encoding="utf-8")


def load_lines(path: Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    # JSON object keys are strings; the plan's turn numbers are ints.
    plan = data.get("plan") or {}
    plan["quirk_turns"] = {int(k): v for k, v in (plan.get("quirk_turns") or {}).items()}
    return data
