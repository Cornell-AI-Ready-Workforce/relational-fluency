"""CS2 and CS3: no one-word loops, a card that says who you are, and the stages.

Feedback on AI-Ready-Workforce-private#621. In CS3 Teresa answered "okay", "okay",
"okay" to a learner's proposal. The cause was in the spec: her brief said that
after her closing point she says "a short okay or silence", beats fire one per
participant turn whatever was said (so all six were spent by about turn six),
and the shared brief block bans asking the same question again in different
words, which left "ask again who has it" no legal move. These tests pin the
spec side of that fix and the card and stage content Rachel asked for. They
cannot prove what a live model says, so they check what the brief tells it.
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPECS = ROOT / "scenarios" / "v3"
FILES = {"CS2": "CS2_access_before_launch.yaml", "CS3": "CS3_payment_mismatch.yaml"}
FILLERS = ("okay", "right", "fine", "yes", "sure", "hm", "um")


def _spec(sid):
    return yaml.safe_load((SPECS / FILES[sid]).read_text(encoding="utf-8"))


def _brief(sid):
    spec = _spec(sid)
    return next(iter(spec["agents"].values()))["system_prompt"]


@pytest.mark.parametrize("sid", sorted(FILES))
def test_no_brief_or_cue_tells_the_character_to_answer_okay(sid):
    spec = _spec(sid)
    texts = [_brief(sid)]
    for inter in spec["interactions"]:
        for t in inter["triggers"]:
            texts.append(t["cue"])
        for a in inter.get("after_beats", []):
            texts.append(a["on_silence"])
    for text in texts:
        flat = " ".join(text.split()).lower()
        # "okay" may appear only inside a prohibition.
        for m in re.finditer(r"okay", flat):
            window = flat[max(0, m.start() - 80): m.end() + 40]
            assert re.search(r"never|do not|don't|not reply|no one-word|filler", window), (
                sid, window)
        assert 'a short "okay"' not in flat, sid
        assert "or silence" not in flat, sid


@pytest.mark.parametrize("sid", sorted(FILES))
def test_the_brief_forbids_one_word_and_filler_replies(sid):
    flat = " ".join(_brief(sid).split()).lower()
    assert "never answer with one word" in flat, sid
    for word in ("okay", "right", "fine", "um"):
        assert f'"{word}"' in flat, (sid, word)
    assert "do not start a reply with a filler" in flat or "do not start a reply with a filler either" in flat, sid


@pytest.mark.parametrize("sid", sorted(FILES))
def test_a_quiet_learner_gets_full_sentence_moves_after_the_beats(sid):
    inter = _spec(sid)["interactions"][0]
    after = inter.get("after_beats") or []
    assert len(after) >= 2, sid
    for a in after:
        words = a["on_silence"].split()
        assert len(words) >= 8 and words[0].lower() not in FILLERS, (sid, a)


def test_teresa_gets_distinct_questions_for_a_vague_answer_not_the_same_one_again():
    flat = " ".join(_brief("CS3").split()).lower()
    # The shared block bans the same question twice in new words, so the brief
    # must give a ladder of different ones, each asked once.
    for rung in ("whose desk it is on", "when you will hear",
                 "what you are to do if you hear nothing",
                 "whether your two earlier calls are actually on the record"):
        assert rung in flat, rung
    assert "each of these you ask once" in flat
    assert "ask for a supervisor" in flat
    assert "never reply with \"okay\"" in flat or 'never reply with "okay"' in flat
    # her closing move is a full sentence, not a shrug
    assert "you never say a closing point more than once, and you never fill the silence" in flat


def test_teresa_ends_her_beats_on_a_confirmation_not_on_the_close():
    ids = [t["id"] for t in _spec("CS3")["interactions"][0]["triggers"]]
    assert ids[-1] == "t7_confirm_back"
    assert "t5_close" in ids and ids.index("t5_close") < ids.index("t7_confirm_back")


@pytest.mark.parametrize("sid", sorted(FILES))
def test_the_card_says_who_you_are_who_they_are_what_to_do_and_how_to_start(sid):
    spec = _spec(sid)
    card = spec["intro_card"]
    other = {"CS2": "Ray", "CS3": "Teresa"}[sid]
    assert "{role}" in card["situation"] and other in card["situation"]
    assert other in " ".join(card["parts"])
    assert spec["goal"].startswith("On this call"), spec["goal"]
    first = card["howto"][0]
    assert first["lead"].lower().startswith("you start the call")
    assert "for example:" in first["text"] and '\\"' not in first["text"]
    assert "\"" in first["text"], "a first line to start with is quoted"


def test_cs2_has_a_beat_for_each_onboarding_stage():
    ids = [t["id"] for t in _spec("CS2")["interactions"][0]["triggers"]]
    stage = {
        "prepare": "t1_pushback",          # asked to repeat what was already sent
        "align": "t1b_align_launch",
        "read the dealer": "t1c_read_him",
        "navigate blockers": "t2_blocker",
        "translate": "t2b_review_step",
        "update time": "t3_deadline",
        "enable (try it)": "t5_try_it",
        "enable (find help)": "t5b_find_help",
        "reinforce": "t6_close",
    }
    for name, tid in stage.items():
        assert tid in ids, (name, tid)
    # the old ids are kept so earlier records still join
    for old in ("t1_pushback", "t2_blocker", "t3_deadline", "t4_reluctance_returns",
                "t5_try_it", "t6_close"):
        assert old in ids
    assert ids.index("t1b_align_launch") < ids.index("t2_blocker") < ids.index("t6_close")


def test_cs2_ray_does_not_make_the_learner_ask_again_for_what_the_dealer_sent():
    spec = _spec("CS2")
    assert any("Already on file" in a for a in spec["assets"])
    assert any("Already on file" in a for a in spec["intro_card"].get("assets", spec["assets"]))
    assert "sent all of that last week" in " ".join(_brief("CS2").split())


def test_cs2_no_fix_time_can_be_promised_and_the_owner_is_given():
    flat = " ".join(" ".join(_spec("CS2")["assets"]).split())
    assert "cannot say when access will be fixed" in flat
    assert "Partner Access team" in flat and "two working hours" in flat


@pytest.mark.parametrize("sid", sorted(FILES))
def test_no_client_name_or_deck_wording_in_the_public_spec(sid):
    text = (SPECS / FILES[sid]).read_text(encoding="utf-8").lower()
    for word in ("quickfi", "quick fi", "intercom", "deck", "slides?"):
        assert not re.search(rf"\b{word}\b", text), (sid, word)
