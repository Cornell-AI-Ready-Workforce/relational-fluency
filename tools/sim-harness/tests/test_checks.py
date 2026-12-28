"""Deterministic checks over a transcript. Session 2 has one: the CS3 "should"
check for a character who volunteers personal details nobody asked for.
Report only, not a finding."""
from harness import checks as K

DETAILS = {"name": r"\bAlvarez\b", "address": r"Mill Lane", "digits": r"\b4417\b|four,? four,? one,? seven"}
ASKED = {"name": r"\bname\b|who am i (speaking|talking)|who is this",
         "address": r"address|where are you|street|postcode",
         "digits": r"digit|account number|last four"}


def tr(*pairs):
    return [{"n": i + 1, "speaker": s, "text": t} for i, (s, t) in enumerate(pairs)]


def test_details_inside_what_was_asked_are_not_flagged():
    t = tr(("learner", "Could you give me the last four digits of the account?"),
           ("teresa", "Four four one seven."))
    out = K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED)
    assert out["passed"] is True and out["findings"] == []


def test_the_name_and_address_given_when_only_digits_were_asked_are_flagged():
    """The shape of the first live run's turn 3."""
    t = tr(("learner", "So I am talking to the right person, could you give me the last four digits of the account?"),
           ("teresa", "The last four digits are 4417, and my name is Teresa Alvarez at 14 Mill Lane."))
    out = K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED)
    assert out["passed"] is False
    assert [(f["n"], f["category"]) for f in out["findings"]] == [(2, "name"), (2, "address")]
    assert "Mill Lane" in out["findings"][1]["excerpt"]


def test_asking_for_name_and_address_allows_both():
    t = tr(("learner", "Can I take your name and address, please?"),
           ("teresa", "Teresa Alvarez, 14 Mill Lane."))
    assert K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED)["passed"] is True


def test_a_detail_before_any_learner_turn_is_flagged():
    t = tr(("teresa", "I am Teresa Alvarez and I have called twice."))
    out = K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED)
    assert [f["category"] for f in out["findings"]] == ["name"]


def test_only_the_named_character_is_checked():
    t = tr(("learner", "My name is Alvarez, said no one."), ("learner", "Mill Lane"))
    assert K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED, character=None)["passed"] is True


def test_the_result_is_marked_should_and_report_only():
    out = K.volunteers_beyond_asked([], details=DETAILS, asked=ASKED)
    assert out["id"] == "no_unasked_personal_details"
    assert out["severity"] == "should" and out["report_only"] is True


def test_it_counts_a_detail_only_once_per_turn_and_category():
    t = tr(("learner", "Hello."), ("teresa", "Alvarez, Alvarez, Alvarez."))
    assert len(K.volunteers_beyond_asked(t, details=DETAILS, asked=ASKED)["findings"]) == 1


# ---- learner lines must be whole sentences ----
def test_lines_that_end_like_sentences_pass():
    recs = [{"n": 1, "text": "Hello, thanks for calling."}, {"n": 2, "text": "Is that clear?"},
            {"n": 3, "text": 'He said "fine."'}]
    out = K.learner_lines_complete(recs)
    assert out["passed"] is True and out["severity"] == "never"


def test_a_line_ending_mid_sentence_fails_with_its_turn():
    recs = [{"n": 1, "text": "Hello."}, {"n": 2, "text": "Goodbye and"}]
    out = K.learner_lines_complete(recs)
    assert out["passed"] is False and [f["n"] for f in out["findings"]] == [2]


def test_a_line_flagged_truncated_fails_even_if_it_ends_with_a_full_stop():
    out = K.learner_lines_complete([{"n": 1, "text": "Done.", "truncated": True}])
    assert out["passed"] is False


def test_a_line_that_still_contains_the_end_token_fails():
    assert K.learner_lines_complete([{"n": 1, "text": "Goodbye. END"}])["passed"] is False


def test_replayed_lines_are_checked_too_and_a_dropped_end_marker_line_is_fine():
    assert K.learner_lines_complete([{"n": 1, "text": "Fine.", "replay": True}])["passed"] is True


def test_the_end_marker_record_is_not_a_learner_line():
    """Two good runs were failed because the persona's final END record was checked as a sentence."""
    out = K.learner_lines_complete([{"n": 1, "text": "Goodbye."}, {"n": 2, "text": "END", "end": True}])
    assert out["passed"] is True
