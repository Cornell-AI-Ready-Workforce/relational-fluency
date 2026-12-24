"""What the simulated learner may know: the participant card, and nothing else.

The source is the JSON the server's own /api/scenarios/<ID> returns to a
participant (no researcher key): the same facts the page shows. Fields are
whitelisted one by one, so a field added to that payload later cannot leak in.
The characters' briefs, cues and beat ids are never read.
"""
from __future__ import annotations

import json
import re
import urllib.request
from typing import Iterable, List


class LeakError(RuntimeError):
    pass


def fetch_view(server_url: str, scenario: str) -> dict:
    with urllib.request.urlopen(f"{server_url.rstrip('/')}/api/scenarios/{scenario}", timeout=15) as r:
        return participant_view(json.loads(r.read()))


def participant_view(raw: dict) -> dict:
    b = raw.get("briefing") or {}
    card = b.get("card") or {}
    first = next((h.get("text", "") for h in (card.get("howto") or b.get("howto") or [])
                  if "for example" in h.get("text", "")), "")
    m = re.search(r'for example:\s*"(.+?)"\s*$', first)
    return {
        "title": raw.get("title", ""),
        "role": (b.get("identity") or {}).get("role", ""),
        "situation": card.get("situation") or b.get("situation", ""),
        "goal": b.get("goal", ""),
        "parts": list(card.get("parts") or []),
        "assets": list(b.get("assets") or []),
        "first_line_example": m.group(1) if m else "",
        "characters": [{"name": c.get("name"), "role": c.get("role")} for c in (raw.get("cast") or [])],
    }


def view_text(view: dict) -> str:
    lines = [f"Scenario: {view['title']}", "", view["situation"], "", f"What you are trying to do: {view['goal']}"]
    lines += [""] + list(view["parts"])
    if view["assets"]:
        lines += ["", "What you have in front of you:"] + [f"- {a}" for a in view["assets"]]
    if view["first_line_example"]:
        lines += ["", f'A first line the card suggests: "{view["first_line_example"]}"']
    return "\n".join(lines)


def assert_no_leak(prompt: str, secrets: Iterable[str], *, min_words: int = 6) -> None:
    """Raise LeakError if any line of the characters' brief or cues (at least
    `min_words` long) appears in the persona's prompt."""
    norm = re.sub(r"\s+", " ", prompt.lower())
    for s in secrets:
        s = re.sub(r"\s+", " ", s.lower()).strip(" -.")
        if len(s.split()) >= min_words and s in norm:
            raise LeakError(f"the persona prompt contains a line of the characters' brief: {s[:60]!r}")
