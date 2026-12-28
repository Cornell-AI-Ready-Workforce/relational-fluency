"""Dec 18 spec changes: pacing-driven checks are `should` (the server fires one beat per learner turn
whatever was said, so a model that follows its brief can still miss them), and a hedged owner or time
('I think') may be answered by asking for both halves."""
from pathlib import Path

import yaml

SPECS = Path(__file__).resolve().parents[1] / "specs"
PACING = {"CS2": {"asks_missing_piece_only", "reluctance_drops_only_after_both"},
          "CS3": {"asks_missing_piece_only", "varied_followups"}}


def items(sid):
    spec = yaml.safe_load((SPECS / f"{sid}.yaml").read_text(encoding="utf-8"))
    out = list(spec.get("global", [])) + list(spec.get("card", []))
    for p in spec["personas"].values():
        out += p.get("expect", [])
    return out


def test_the_pacing_driven_checks_are_should_in_both_specs():
    for sid, ids in PACING.items():
        found = {e["id"]: e["severity"] for e in items(sid) if e["id"] in ids}
        assert set(found) == ids, (sid, found)
        assert set(found.values()) == {"should"}, (sid, found)


def test_asks_missing_piece_only_accepts_both_halves_after_a_guess():
    for sid in ("CS2", "CS3"):
        ask = next(e for e in items(sid) if e["id"] == "asks_missing_piece_only")["ask"].lower()
        assert "guess" in ask and "both" in ask and "i think" in ask, (sid, ask)


def test_nothing_else_was_demoted():
    for sid in ("CS2", "CS3"):
        spec = yaml.safe_load((SPECS / f"{sid}.yaml").read_text(encoding="utf-8"))
        must = {e["id"] for e in items(sid) if e["severity"] == "must"}
        assert must, sid
        assert not must & PACING[sid]
