"""#315: CS1's Dale said "That is what everyone says" three or four times in
two runs. His brief told him to say it whenever the agent apologised in
general words, with no limit, so the model repeated it.

CS1 content change (a practice scenario, not a study encounter): the line is
said once in the call, and a later general apology gets a question in his own
words instead.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import scenarios_v3 as v3  # noqa: E402

PHRASE = "that is what everyone says"


def _dale_prompt() -> str:
    sc = v3.compile_scenario("CS1")
    return " ".join(next(a for a in sc.cast if a.id == "dale").system_prompt.split())


def test_dale_says_the_catchphrase_once_and_is_told_not_to_repeat_it():
    prompt = _dale_prompt()
    low = prompt.lower()
    start = low.index(PHRASE)
    rule = low[start - 200:start + 500]
    assert "once in the whole call" in rule, rule
    assert "do not say it again" in rule, rule


def test_a_later_general_apology_still_gets_an_answer():
    low = _dale_prompt().lower()
    start = low.index(PHRASE)
    assert "ask what exactly" in low[start:start + 700]


def test_the_catchphrase_is_not_in_any_beat_cue_or_silence_line():
    """The beats and their on_silence lines are where a line gets repeated for
    free; the catchphrase belongs only in the brief's one rule."""
    spec = v3.load_spec("CS1")
    for i in spec["interactions"]:
        for t in i.get("triggers") or []:
            for field in ("cue", "on_silence"):
                assert PHRASE not in " ".join(str(t.get(field, "")).lower().split())
