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

from server import switch_check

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
    assert ids[-1] == "t7_say_it_plainly"
    assert "t5_close" in ids and ids.index("t5_close") < ids.index("t7_say_it_plainly")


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
        "align + read the dealer": "t1b_align_launch",     # what launch means, and his readiness, time and style
        "navigate blockers": "t2_blocker",
        "translate (why an application is held up)": "t2b_why_held_up",
        "update time": "t3_deadline",
        "enable (try it, find help)": "t5_try_it",
        "reinforce": "t6_close",
    }
    for name, tid in stage.items():
        assert tid in ids, (name, tid)
    # the old ids are kept so earlier records still join
    for old in ("t1_pushback", "t2_blocker", "t3_deadline", "t4_reluctance_returns",
                "t5_try_it", "t6_close"):
        assert old in ids
    assert len(ids) <= 8, "Ray follows the beats one per learner turn: more than eight were too many to keep up with"
    assert ids.index("t1b_align_launch") < ids.index("t2_blocker") < ids.index("t6_close")


def test_cs2_ray_does_not_make_the_learner_ask_again_for_what_the_dealer_sent():
    # The card's "What you know" says it once (the sections layout replaced the old assets bullets).
    know = " ".join(_spec("CS2")["intro_card"]["sections"]["know"])
    assert "staff list" in know and "last week" in know and "Don't ask Ray for them again" in know
    assert "sent all of that last week" in " ".join(_brief("CS2").split())


def test_cs2_access_is_fixed_on_the_call_and_the_limits_are_stated():
    sec = _spec("CS2")["intro_card"]["sections"]
    assert "Have the Partner Access team add Ray and Luis during this call" in sec["can"]
    cannot = " ".join(sec["cannot"])
    assert "Quote estimates or promise approval" in cannot and "Skip the automatic checks" in cannot
    # Who decides that he is in: the switch check, not Ray's brief.
    assert _spec("CS2")["switch_check"] == switch_check.RULE
    assert "Partner Access" in switch_check.PROMPT and "resending an invitation" in switch_check.PROMPT
    assert "you still cannot log in" in switch_check.LINES["locked"]


@pytest.mark.parametrize("sid", sorted(FILES))
def test_no_client_name_or_deck_wording_in_the_public_spec(sid):
    text = (SPECS / FILES[sid]).read_text(encoding="utf-8").lower()
    for word in ("intercom", "deck", "slides?"):
        assert not re.search(rf"\b{word}\b", text), (sid, word)


def test_ray_has_a_brief_he_can_follow():
    spec = _spec("CS2")
    cues = sum(len(t["cue"].split()) for t in spec["interactions"][0]["triggers"])
    # Brief and beat cues were 1,705 and 750 words, and Ray lost track of which condition applied.
    assert len(_brief("CS2").split()) <= 1300
    assert cues <= 400


@pytest.mark.parametrize("sid", sorted(FILES))
def test_a_character_never_ends_the_call_and_a_silence_or_refusal_is_not_goodbye(sid):
    flat = " ".join(_brief(sid).split())
    assert "never end the call" in flat and "hanging up" in flat
    assert "end-conversation tool" in flat


def test_cs3_keeps_the_account_digits_and_the_case_reference_apart():
    flat = " ".join(_brief("CS3").split())
    assert "last four digits belong to your account" in flat and "never a case number" in flat


@pytest.mark.parametrize("sid", sorted(FILES))
def test_no_beat_cue_starts_a_reply_with_alright(sid):
    for t in _spec(sid)["interactions"][0]["triggers"]:
        for field in ("cue", "on_silence"):
            assert not re.match(r"\W*(alright|all right)\b", t.get(field, ""), re.IGNORECASE), (t["id"], field)
    assert "alright" in _brief(sid).lower()        # it is on the list of fillers the character may not use


@pytest.mark.parametrize("sid", sorted(FILES))
def test_only_a_real_goodbye_ends_it_and_a_character_never_answers_its_own_question_yes(sid):
    flat = " ".join(_brief(sid).split())
    assert "Only a real goodbye" in flat and "someone will get back to you" in flat
    assert 'never say "yes" or "that is correct" to your own question' in flat


def test_cs3_has_enough_different_quiet_lines_that_the_second_cycle_does_not_repeat_the_first():
    # The server runs this list twice (KEEP_GOING_CYCLES = 2, shared with the study scenarios).
    after = [a["on_silence"] for a in _spec("CS3")["interactions"][0]["after_beats"]]
    assert len(after) >= 8 and len(set(after)) == len(after)


def test_ray_asks_nothing_when_the_line_is_quiet_so_he_has_nothing_to_answer_himself():
    # The old first quiet line made Ray ask a question and the next one made him answer it (a role swap in the
    # harness's second round). These are statements, and there are enough that the server's second cycle differs.
    after = [a["on_silence"] for a in _spec("CS2")["interactions"][0]["after_beats"]]
    assert len(after) >= 8 and len(set(after)) == len(after)
    for line in after:
        assert "ask no question" in line.lower() and not line.lower().startswith("ask"), line
        assert "full sentence" in line.lower()


@pytest.mark.parametrize("sid", sorted(FILES))
def test_a_character_says_goodbye_once_and_not_again_while_the_line_stays_open(sid):
    flat = " ".join(_brief(sid).split())
    assert "You say goodbye once" in flat and "never say goodbye again" in flat


def _flat(sid):
    return " ".join(_brief(sid).split())


def _cue(sid, tid):
    return " ".join(next(t for t in _spec(sid)["interactions"][0]["triggers"] if t["id"] == tid)["cue"].split())


# ---- Dec 18, fourth round: content changes from the client's strategy deck (paraphrased, no names) -------------

def test_cs3_asks_the_learner_to_say_it_plainly_and_never_states_the_plan_herself():
    flat = _flat("CS3")
    assert "So who's got it, and by when?" in flat
    assert "never state the team, the reference or the time yourself" in flat
    assert "ask for the missing piece" in flat
    assert "is that right?" not in flat and "say it back to them" not in flat
    cue = _cue("CS3", "t7_say_it_plainly")
    assert "So who's got it, and by when?" in cue and "never" in cue


def test_cs3_card_has_the_automated_insurance_check_and_teresa_asks_how_they_know():
    know = " ".join(_spec("CS3")["intro_card"]["sections"]["know"])
    assert "An automated check flagged an expired certificate on her account last week." in know
    assert "nobody has confirmed" in know.lower()
    flat = _flat("CS3")
    assert "you do not know about the certificate" in flat
    assert "how they know" in flat and "review team will check" in flat


def test_cs3_first_contact_got_only_an_automated_reply_and_she_wants_a_person_who_will_not_make_her_start_again():
    know = " ".join(_spec("CS3")["intro_card"]["sections"]["know"])
    assert "automated reply" in know and "No reply was sent" not in know
    flat = _flat("CS3")
    assert "automated reply" in flat and "start again" in flat


def test_cs2_has_no_human_review_and_the_deals_are_checked_automatically_against_sixteen_categories():
    spec = _spec("CS2")
    text = " ".join(str(x) for x in (spec["setup"], spec["intro_card"], spec["actor_setup"], _brief("CS2"))).lower()
    assert "human review" not in text and "a person checks each" not in text
    sec = spec["intro_card"]["sections"]
    card = " ".join(sec["know"] + sec["can"] + sec["cannot"])
    assert "checked automatically" in card and "human review" not in card
    for word in ("business", "fraud", "pricing", "insurance", "credit"):       # the card names the kinds of check
        assert word in card, word
    assert "human review" not in _brief("CS2").lower()


def test_cs2_ray_asks_why_a_buyers_application_is_held_up_and_never_answers_it_himself():
    flat = _flat("CS2")
    assert "why a buyer's application can get held up" in flat
    assert "does not explain anything" in flat and "never answer your own question" in flat
    assert "held up" in _cue("CS2", "t2b_why_held_up")


def test_cs2_the_access_problem_has_a_cause_the_learner_can_find_and_ray_does_not_know_it():
    know = " ".join(_spec("CS2")["intro_card"]["sections"]["know"])
    assert "Likely cause:" in know and "set up automatically from the staff page" in know and "website" in know
    assert "Ray and Luis aren't on that page" in know
    flat = _flat("CS2")
    assert "staff page" not in _brief("CS2") and "onboarding agent" not in _brief("CS2")   # the cause is the learner's to find
    assert "you do not know why" in flat and "got no invitation" in flat


def test_cs2_getting_in_is_not_being_willing_and_a_list_of_features_does_not_win_him():
    for state in ("in_new", "in"):
        assert "not agree to try it" in switch_check.LINES[state].lower()
    assert "list of two or more features" in switch_check.PROMPT
    assert "explaining the automatic checks" in switch_check.PROMPT
    assert "Do not take it back" in switch_check.LINES["yes"]


@pytest.mark.parametrize("sid", sorted(FILES))
def test_right_anyway_is_on_the_list_of_openers_a_character_may_not_use(sid):
    assert '"Right, anyway"' in _flat(sid)


def test_cs3_brief_gives_no_closing_sentence_for_teresa_to_parrot():
    # In the full set every strong run, and one off-topic run, said this exact sentence, the one quoted in her brief,
    # and the off-topic run said it twice. The brief describes what she does next; it does not hand her the words.
    flat = _flat("CS3")
    assert "I will watch for the reply tomorrow and call back if there is nothing" not in flat
    assert "in different words each time" in flat or "never use the same words twice" in flat


@pytest.mark.xfail(strict=True, reason="The switch-check brief applies this only after Ray has asked why; "
                                       "the rule for any policy answer is not in the version that was tested.")
def test_cs2_ray_answers_any_it_is_policy_with_that_tells_him_nothing_not_only_after_he_asked_why():
    # Full set: 3 of 3 weak runs let "it is just policy" and "that is the rule" pass, because the rule sat only in
    # the bullet that fires after Ray has asked why an application is held up.
    flat = _flat("CS2")
    assert 'about anything' in flat.lower() and '"it is policy", "it is the rule" or "compliance"' in flat.lower()
    assert "that tells you nothing" in flat


def test_cs2_ray_goes_quiet_when_lectured_in_one_short_sentence_that_still_says_something():
    flat = _flat("CS2")
    assert "If they hurry, lecture or criticise you, answer in one short sentence of under ten words" in flat
    assert len(_brief("CS2").split()) <= 1300


def test_cs2_what_you_know_is_these_five_facts_in_this_order_and_the_last_can_do_names_where_to_get_help():
    sec = _spec("CS2")["intro_card"]["sections"]
    assert [k.split(":")[0] for k in sec["know"]] == ["The program", "Already on file", "Access", "Likely cause", "Why deals get held"]
    assert "Don't ask Ray for them again." in sec["know"][1]
    assert sec["can"][-1] == "Book a check-in, and tell him where to get help: Partner Support, weekdays 8 to 6"


def test_cs3_what_you_know_is_these_four_facts_in_this_order_with_no_address():
    spec = _spec("CS3")
    sec = spec["intro_card"]["sections"]
    assert [k.split(":")[0] for k in sec["know"]] == ["Account", "First contact, four days ago", "Second contact, yesterday", "A possible lead"]
    assert "account ending 4417" in sec["know"][0] and "Nobody has confirmed it caused the charge" in sec["know"][3]
    flat = " ".join(str(x) for x in (spec["setup"], spec["intro_card"], spec["assets"], spec["actor_setup"], _brief("CS3")))
    assert "Mill Lane" not in flat and "address" not in " ".join(sec["know"]).lower()


@pytest.mark.parametrize("sid", ["CS2", "CS3"])       # CS1 keeps its unlabelled facts; the card draws them as plain lines
def test_every_fact_is_one_line_with_a_label_the_card_can_bold(sid):
    import re
    spec = yaml.safe_load(next(SPECS.glob(f"{sid}_*.yaml")).read_text(encoding="utf-8"))
    for item in spec["intro_card"]["sections"]["know"]:
        assert re.match(r"^[^:.]{2,28}:\s+\S", item), item


def test_cs2_ray_says_that_tells_him_nothing_only_to_a_bare_policy_answer_and_takes_any_plain_reason():
    flat = _flat("CS2")
    assert "When they give a plain reason, say back in a full sentence" in flat
    assert "If all they give is policy, a rule or compliance" in flat
    assert "that does not explain anything" in flat
