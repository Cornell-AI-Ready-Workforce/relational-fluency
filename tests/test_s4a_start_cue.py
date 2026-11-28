"""S4A's own start cue (2026-11-27).

Dan chairs S4A, so "You start the conversation" read as the participant
running the meeting. The card carries its own wording and the page uses it;
every other scenario keeps the general line.
"""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
GENERAL = "You start the conversation. Say hello when you're ready."


def _card(name):
    spec = yaml.safe_load((ROOT / "scenarios" / "v3" / name).read_text(encoding="utf-8"))
    return spec["intro_card"]


def test_s4a_card_has_its_own_start_cue():
    cue = _card("S4A_internal_rollout.yaml")["start_cue"]
    assert "hello" in cue.lower() and "Dan" in cue
    assert "You start the conversation" not in cue


def test_other_scenarios_keep_the_general_cue():
    for path in sorted((ROOT / "scenarios" / "v3").glob("*.yaml")):
        if path.name.startswith("S4A_"):
            continue
        assert "start_cue" not in _card(path.name), path.name


def test_the_page_prefers_the_cards_cue_and_falls_back():
    page = (ROOT / "static" / "v2.html").read_text(encoding="utf-8")
    assert "startCueText = (card && card.start_cue) || '';" in page
    assert '(startCueText || "' + GENERAL + '")' in page
