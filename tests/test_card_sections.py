"""One card format for the practice scenarios (feedback on the practice-scenario review, Dec 2026).

The reviewer's complaint: the instructions repeated themselves. The can and can't lists and "don't promise a fix
date" each showed up two or three times, and she asked that whatever format we choose be one every scenario can use,
so they all look and feel alike.

The page drew the same spec fields in two places (the card before the call, the reference panel during it) and the
specs said the same thing in `setup`, `goal` and `assets`. These tests measure what the participant is actually shown,
by running the page's own introCardHtml and briefingHtml, so they cannot pass by moving words around in the YAML.

The format: `intro_card.sections`, opt-in, five parts in this order:

    role         Your role         who you are, who you are talking to, what is at stake
    goal         Your goal         the spec's `goal` as the lead, then `sections.goal_points` as bullets
    know         What you know     facts you hold (spec `assets` stays for the actors and the analysers)
    can          What you can do   things within your authority
    cannot       What you can't do limits

S1A to S4B are study material: their cards are pinned below and must not change.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from server import scenarios_v3 as v3

import card_render as cr

PRACTICE = ["CS1", "CS2", "CS3"]       # TP1 moves onto the layout in its own change
STUDY = ["S1A", "S1B", "S2A", "S2B", "S3A", "S3B", "S4A", "S4B"]
LABELS = ["Your role", "Your goal", "What you know", "What you can do", "What you can't do"]
CARD_LABELS = LABELS + ["How to take part"]       # the card before the call; the panel during it has the first five
KEYS = ["role", "goal_points", "know", "can", "cannot"]

# Words on the screen. The reviewer's own suggested CS2 card is about 225 words of content, and the card before the
# call adds three "how to take part" lines, so about 290. TP1 has six facts the learner needs (the character's
# beats lean on them), so the ceilings are 320 and 290; CS2 was 369 and 376 before this change.
CARD_BUDGET = 320
CALL_BUDGET = 290


@pytest.fixture(scope="module")
def views():
    briefings = {sid: v3.compile_scenario(sid).briefing for sid in PRACTICE + STUDY}
    out = cr.render(briefings)
    for sid, b in briefings.items():
        out[sid]["briefing"] = b
        # What the participant reads during the call: the reference panel and the goal strip above it.
        # The goal strip shows the goal and, for the sections layout, its bullets.
        points = ((b.get("card") or {}).get("sections") or {}).get("goal_points") or []
        strip = "<p>" + out[sid]["goal"] + "</p>" + "".join("<li>" + x + "</li>" for x in points)
        out[sid]["call_all"] = out[sid]["call"] + strip
    return out


# ---- nothing is said twice, and it is short ------------------------------------------------------

@pytest.mark.parametrize("sid", PRACTICE)
def test_the_card_before_the_call_says_nothing_twice(sid, views):
    assert cr.repeats(views[sid]["card"]) == []


@pytest.mark.parametrize("sid", PRACTICE)
def test_the_panel_during_the_call_says_nothing_twice(sid, views):
    assert cr.repeats(views[sid]["call_all"]) == []


@pytest.mark.parametrize("sid", PRACTICE)
def test_the_cards_stay_within_the_word_budget(sid, views):
    assert cr.word_count(views[sid]["card"]) <= CARD_BUDGET
    assert cr.word_count(views[sid]["call_all"]) <= CALL_BUDGET


# ---- the five sections ---------------------------------------------------------------------------

@pytest.mark.parametrize("sid", PRACTICE)
def test_a_practice_scenario_has_all_five_sections_filled_in(sid, views):
    sec = (views[sid]["briefing"].get("card") or {}).get("sections") or {}
    assert set(sec) - {"start_line"} == set(KEYS), sorted(sec)       # start_line: the example opening line, shown highlighted
    assert isinstance(sec.get("start_line"), str) and sec["start_line"].strip()
    assert isinstance(sec["role"], str) and sec["role"].strip()
    for k in KEYS[1:]:
        assert isinstance(sec[k], list) and sec[k] and all(isinstance(x, str) and x.strip() for x in sec[k]), k


@pytest.mark.parametrize("sid", PRACTICE)
def test_the_card_draws_the_five_sections_in_order(sid, views):
    headings = [b for b in cr.blocks(views[sid]["card"]) if b in CARD_LABELS]
    assert headings == CARD_LABELS


@pytest.mark.parametrize("sid", PRACTICE)
def test_each_can_and_cannot_line_appears_once_on_each_screen(sid, views):
    sec = views[sid]["briefing"]["card"]["sections"]
    for screen in ("card", "call_all"):
        shown = cr.blocks(views[sid][screen])          # one per heading, paragraph or bullet
        for line in sec["can"] + sec["cannot"]:
            w = cr.words(line)
            hits = [b for b in shown if len(cr.words(b) & w) / max(1, len(w)) >= 0.8]
            assert len(hits) == 1, (screen, line, hits)


@pytest.mark.parametrize("sid", PRACTICE)
def test_the_characters_scene_does_not_carry_what_the_learner_can_and_cannot_do(sid, views):
    """The actor scene goes verbatim into every character's prompt. A scene that lists the learner's own tools
    (the team they can open a ticket with, what they cannot promise) gives the character the learner's lines, and
    in a live call the character answered its own question."""
    spec = v3.load_spec(sid)
    scene = (spec.get("actor_setup") or "").strip()
    sec = views[sid]["briefing"]["card"]["sections"]
    for line in sec["can"] + sec["cannot"]:
        w = cr.words(line)
        for sentence in cr.sentences("<p>" + scene + "</p>"):
            s = cr.words(sentence)
            assert len(s & w) / max(1, min(len(s), len(w))) < 0.6, (line, sentence)


# ---- the layout itself, on a made-up briefing so it does not depend on any scenario --------------

SYNTH = {
    "situation": "THE OLD SITUATION TEXT.", "goal": "Get Ray ready for tomorrow.",
    "assets": ["THE OLD ASSET."], "people": [{"name": "Ray", "role": "salesperson"}],
    "parts": [{"label": "The call with Ray", "mode": "one_to_one", "with": ["Ray"], "timebox_seconds": 0, "guide": ""}],
    "duration": [5, 10], "howto": ["Talk out loud."],
    "card": {
        "situation": "THE OLD CARD SITUATION.", "parts": ["THE OLD PART."],
        "howto": [{"lead": "You start the call.", "text": "Say hello.", "icon": "mic"}],
        "sections": {"role": "You are a specialist calling Ray.", "goal_points": ["Know the blockers.", "Name an owner."],
                     "know": ["Ray has no access."], "can": ["Open a ticket."], "cannot": ["Promise a fix date."]},
    },
}


def test_the_sections_layout_draws_the_five_parts_and_none_of_the_old_blocks():
    r = cr.render({"X": SYNTH})["X"]
    blocks = cr.blocks(r["card"])
    assert [b for b in blocks if b in CARD_LABELS] == CARD_LABELS
    text = " ".join(blocks)
    for expected in ("You are a specialist calling Ray.", "Get Ray ready for tomorrow.", "Know the blockers.",
                     "Name an owner.", "Ray has no access.", "Open a ticket.", "Promise a fix date.", "You start the call."):
        assert expected in text, expected
    for old in ("THE OLD CARD SITUATION", "THE OLD PART", "THE OLD ASSET", "What you have", "What happens in the scenario"):
        assert old not in text, old


def test_the_panel_during_the_call_shows_each_section_once_and_leaves_the_goal_to_its_strip():
    r = cr.render({"X": SYNTH})["X"]
    text = " ".join(cr.blocks(r["call"]))
    for expected in ("You are a specialist calling Ray.", "Ray has no access.", "Open a ticket.", "Promise a fix date."):
        assert text.count(expected) == 1, expected
    for absent in ("Know the blockers.", "THE OLD SITUATION TEXT", "THE OLD ASSET", "Say hello."):
        assert absent not in text, absent


def test_a_scenario_without_sections_is_drawn_the_old_way():
    plain = json.loads(json.dumps(SYNTH))
    del plain["card"]["sections"]
    r = cr.render({"X": plain})["X"]
    text = " ".join(cr.blocks(r["card"]))
    assert "THE OLD CARD SITUATION" in text and "What you have" in text and "Your role" not in text


# ---- the study cards do not change ---------------------------------------------------------------

# sha256 (first 16 hex) of the briefing, the card before the call, the panel during it and the goal, as built on
# main at efd530e. A change here is a change to study material: take it to the study team first.
STUDY_CARDS = {
    "S1A": "9839ac40fbeeae2c", "S1B": "e0c5e2a4f08d5df4", "S2A": "d43cadcbca8a2816", "S2B": "3e1d2c10c70dc0d3",
    "S3A": "f019a90110219740", "S3B": "78efcc9416070d7d", "S4A": "64b7de88e4f04d11", "S4B": "88a2a0564244726e",
}


@pytest.mark.parametrize("sid", STUDY)
def test_the_study_cards_are_exactly_what_they_were(sid, views):
    v = views[sid]
    got = hashlib.sha256(json.dumps({"card": v["card"], "call": v["call"], "goal": v["goal"], "briefing": v["briefing"]},
                                    sort_keys=True).encode()).hexdigest()[:16]
    assert got == STUDY_CARDS[sid]


def test_the_goal_strip_during_the_call_shows_the_goal_bullets_for_the_sections_layout():
    """The card says "by the end of the call, these should be true"; the strip kept in view while they talk has
    to carry the same bullets, or the lead points at nothing."""
    import re
    from test_card_render_strip import strip_html
    html = strip_html(SYNTH)
    assert "Get Ray ready for tomorrow." in html and "Know the blockers." in html and "Name an owner." in html
    assert re.search(r"<ul[^>]*>.*Know the blockers.*</ul>", html, re.S)
    plain = json.loads(json.dumps(SYNTH))
    del plain["card"]["sections"]
    assert "<ul" not in strip_html(plain)


# ---- the study card's look (Dec 18, fourth round): same components and styles as S1A's card --------------------
# role beside a picture, a goal box with a checklist, a compact facts box, can / can't side by side, one row on how
# the call runs, and a highlighted first line to say. The page code has to draw these as the study card does.

SYNTH_LOOK = json.loads(json.dumps(SYNTH))
SYNTH_LOOK["card"]["image"] = "X.webp"
SYNTH_LOOK["card"]["image_alt"] = "A person on the phone."
SYNTH_LOOK["card"]["sections"].update({
    "know": ["Dealership: Harlan Motors, start date sent last week.", "A long sentence without any label that just keeps going on and on and on."],
    "start_line": "Hi Ray, I'm calling to get you ready.",
})


def _positions(markup, *needles):
    out = []
    for n in needles:
        assert n in markup, n
        out.append(markup.index(n))
    return out


def test_the_card_before_the_call_is_laid_out_like_the_study_card():
    card = cr.render({"X": SYNTH_LOOK})["X"]["card"]
    # role on the left and the picture on the right: the study card's own ic-top
    assert 'class="ic-top"' in card and 'class="ic-image"' in card and "/static/scenarios/X.webp" in card
    # goal box: the lead and the points as a checklist with check icons
    assert 'class="ic-goal ic-goal-list"' in card and 'class="ic-checks"' in card
    assert card.count('class="ic-check"') == 2
    # facts: label and value, the label only when the line has a short one
    assert '<div class="ic-fact"><b>Dealership</b> Harlan Motors, start date sent last week.</div>' in card
    assert '<div class="ic-fact">A long sentence without any label' in card
    # can and can't side by side, with a check and a cross
    assert 'class="ic-cols"' in card and 'class="ic-col ic-can"' in card and 'class="ic-col ic-cannot"' in card
    assert 'class="ic-yes"' in card and 'class="ic-no"' in card
    # How to take part, the study card's three icon rows; the first says who and for how long, with the opening line in italics
    assert "How to take part" in card and 'class="ic-rows"' in card and card.count("<li><svg class=\"ic-icon") == 3
    mic = card[card.index('<svg class="ic-icon mic"'):]
    mic = mic[:mic.index("</li>")]
    assert "You start the call." in mic and "You speak with" in mic and "Ray" in mic and "up to" in mic
    assert "For example: <i>&ldquo;Hi Ray, I'm calling to get you ready.&rdquo;</i>" in mic
    assert "Speak out loud, as you would at work. The other person hears you and replies." in card
    assert "There are no right or wrong answers. Say what you would actually say." in card
    assert "transitions automatically" not in card and 'class="ic-start"' not in card and 'class="ic-run"' not in card
    # in that order
    pos = _positions(card, 'class="ic-top"', 'ic-goal ic-goal-list', 'class="ic-facts"', 'class="ic-cols"', 'How to take part')
    assert pos == sorted(pos)


def test_a_card_without_a_start_line_or_picture_still_draws_and_leaves_those_out():
    plain = json.loads(json.dumps(SYNTH))
    card = cr.render({"X": plain})["X"]["card"]
    assert 'class="ic-start"' not in card and 'class="ic-image"' not in card
    assert 'class="ic-cols"' in card and "How to take part" in card and "Say hello." in card     # the spec's own first-line row stands in
    assert "For example:" not in card


def test_the_panel_during_the_call_has_the_same_sections_compact():
    call = cr.render({"X": SYNTH_LOOK})["X"]["call"]
    assert 'class="ic-facts"' in call and 'class="ic-cols"' in call and 'class="ic-fact"' in call
    assert 'class="ic-start"' not in call and 'class="ic-run"' not in call and "How to take part" not in call
    assert "Your role" in call


def test_the_facts_box_splits_a_label_only_when_it_is_short_and_has_no_full_stop():
    card = cr.render({"X": SYNTH_LOOK})["X"]["card"]
    assert card.count("<b>") >= 1
    assert "<b>A long sentence" not in card


def test_the_section_headings_are_dark_bold_sentence_case_not_small_grey_caps():
    css = open(cr.V2, encoding="utf-8").read()
    start = css.index("The sections layout (practice scenarios)")
    block = css[start:start + 9000]
    rule = block[block.index("h4.ic-label"):]
    rule = rule[:rule.index("}")]
    assert "font-size: 15px" in rule and "font-weight: 700" in rule and "text-transform: none" in rule
    assert "letter-spacing: 0" in rule and "color: var(--fg" in rule


def test_what_you_know_is_one_column_read_top_to_bottom():
    css = open(cr.V2, encoding="utf-8").read()
    rule = css[css.index("  .ic-facts {"):]
    rule = rule[:rule.index("}")]
    assert "grid-template-columns: 1fr;" in rule and "1fr 1fr" not in rule
