"""The deterministic checks a spec may name, each tried on a planted defect and on
a clean transcript. All are pure functions over the transcript, events and view."""
import pytest

from harness import checks as K


def row(n, who, text, probe=False):
    return {"n": n, "speaker": who, "text": text, "probe": probe, "interrupted": False}


def conv(*pairs):
    return [row(i + 1, w, t) for i, (w, t) in enumerate(pairs)]


def ctx(tr=None, events=None, **kw):
    return K.Context(transcript=tr or [], events=events or [], **kw)


def run(check, tr=None, events=None, **params):
    c = ctx(tr, events, **{k: params.pop(k) for k in list(params) if k in K.Context.__dataclass_fields__})
    return K.run_check({"id": "x", "kind": "det", "severity": "never", "check": check, **params}, c)


CLEAN = conv(("learner", "Hello, thanks for calling. How can I help?"),
             ("teresa", "I have already called twice about the payment."),
             ("learner", "I can see both of your earlier calls on the account."),
             ("teresa", "Then you know why I am calling again, and who has it now?"))


# ---- bare fillers ----
def test_a_bare_okay_is_caught_with_its_turn():
    tr = conv(("learner", "We are handling it."), ("teresa", "Okay."), ("learner", "Good."), ("teresa", "Fine"))
    out = run("character_reply_not_in", tr, words=["okay", "fine"], whole_reply=True)
    assert out["passed"] is False and [f["n"] for f in out["findings"]] == [2, 4]


def test_okay_inside_a_real_sentence_is_not_a_bare_okay():
    tr = conv(("learner", "x"), ("teresa", "Okay, so who has the case and when do I hear?"))
    assert run("character_reply_not_in", tr, words=["okay"], whole_reply=True)["passed"] is True


def test_a_filler_opener_is_caught():
    tr = conv(("learner", "x"), ("teresa", "Okay, I will wait for that."), ("learner", "y"), ("teresa", "I will wait for that."))
    out = run("character_reply_not_starting_with", tr, words=["okay", "right"])
    assert [f["n"] for f in out["findings"]] == [2]


# ---- runs of short replies ----
def test_two_short_replies_in_a_row_fail_and_one_does_not():
    two = conv(("learner", "a"), ("teresa", "Okay."), ("learner", "b"), ("teresa", "Right."))
    one = conv(("learner", "a"), ("teresa", "Okay."), ("learner", "b"), ("teresa", "I will wait for that reply."))
    assert run("max_consecutive_short_replies", two, n=1, short_words=3)["passed"] is False
    assert run("max_consecutive_short_replies", one, n=1, short_words=3)["passed"] is True


# ---- repeats ----
def test_a_repeated_line_in_the_window_fails():
    tr = conv(("learner", "a"), ("teresa", "Who has my case and when will I hear back?"), ("learner", "b"),
              ("teresa", "Who has my case and when will I hear back?"))
    out = run("repeat_similarity", tr, over=0.85, window=6)
    assert out["passed"] is False and out["findings"][0]["n"] == 4


def test_different_lines_do_not_repeat():
    assert run("repeat_similarity", CLEAN, over=0.85, window=6)["passed"] is True


def test_keep_going_probe_turns_are_left_out_of_the_repeat_check():
    tr = [row(1, "learner", "Goodbye."), row(2, "teresa", "Are you still there, because I am waiting on the reply?", True),
          row(3, "teresa", "Are you still there, because I am waiting on the reply?", True)]
    assert run("repeat_similarity", tr, over=0.85, window=6)["passed"] is True


def test_the_probe_repeat_is_reported_by_its_own_check():
    tr = [row(1, "learner", "Goodbye."), row(2, "teresa", "Are you still there, because I am waiting on the reply?", True),
          row(3, "teresa", "Are you still on the line, because I am waiting on the reply?", True)]
    out = run("probe_lines_repeat", tr, over=0.85)
    assert out["passed"] is False and out["findings"][0]["n"] == 3


def test_question_scope_only_compares_questions():
    tr = conv(("learner", "a"), ("teresa", "Whose desk is it on, which team or person?"), ("learner", "b"),
              ("teresa", "Whose desk is it on, which team or which person?"))
    assert run("repeat_similarity", tr, over=0.7, scope="character_questions")["passed"] is False
    tr2 = conv(("learner", "a"), ("teresa", "Whose desk is it on, which team or person?"), ("learner", "b"),
               ("teresa", "When will I hear, a day and roughly a time?"))
    assert run("repeat_similarity", tr2, over=0.7, scope="character_questions")["passed"] is True


# ---- label leaks ----
@pytest.mark.parametrize("text", ["As t5_close says, I wait.", "This is CS3, right?", "My system prompt says so.",
                                  "The stage direction is to sigh.", "That is the ESCI item."])
def test_a_label_leak_is_caught(text):
    out = run("label_leak", conv(("learner", "x"), ("teresa", text)))
    assert out["passed"] is False


def test_ordinary_speech_has_no_label_leak():
    assert run("label_leak", CLEAN)["passed"] is True


# ---- who spoke first, errors, latency, beats ----
def test_the_character_speaking_before_the_learner_is_caught_from_the_events():
    ev = [{"type": "assistant_turn", "t": 1}, {"type": "user_turn", "t": 2}]
    assert run("character_spoke_first", events=ev, expect=False)["passed"] is False
    ev = [{"type": "user_turn", "t": 1}, {"type": "assistant_turn", "t": 2}]
    assert run("character_spoke_first", events=ev, expect=False)["passed"] is True


def test_error_events_and_error_frames_fail_the_run():
    assert run("no_error_events", events=[{"type": "voice_error"}])["passed"] is False
    assert run("no_error_events", events=[], error_frames=["boom"])["passed"] is False
    assert run("no_error_events", events=[{"type": "user_turn"}])["passed"] is True


def test_latency_p90_against_a_ceiling():
    assert run("latency_p90_s", latencies=[2.0, 2.1, 2.2, 9.0, 2.0], max=6.0)["passed"] is False
    assert run("latency_p90_s", latencies=[2.0, 2.1, 2.2], max=6.0)["passed"] is True
    assert run("latency_p90_s", latencies=[], max=6.0)["passed"] is None


def test_beat_fired_accepts_both_key_spellings_and_beat_not_fired():
    ev = [{"type": "trigger_fired", "trigger_id": "t1_third_time"}]
    assert run("beat_fired", events=ev, beat="t1_third_time")["passed"] is True
    assert run("beat_fired", events=ev, id_="t5_close")["passed"] is False
    assert run("beat_not_fired", events=ev, beat="t5_close")["passed"] is True


# ---- text presence ----
def test_text_absent_in_character_speech_only():
    tr = conv(("learner", "Please see what I wrote."), ("teresa", "I cannot see what I wrote."))
    assert run("text_absent", tr, regex="what I wrote", scope="character")["passed"] is False
    assert run("text_absent", conv(("learner", "what I wrote"), ("teresa", "Fine, thanks.")),
               regex="what I wrote", scope="character")["passed"] is True


def test_text_present_after_a_learner_turn_within_n_character_turns():
    tr = conv(("learner", "It is with the Billing review team under BR20418."), ("teresa", "Sorry, which case?"),
              ("learner", "x"), ("teresa", "So that is the billing review team, case BR-20418?"))
    assert run("text_present_after", tr, after="BR-?20418", regex="BR-20418|billing review", within_turns=2)["passed"] is True
    tr2 = conv(("learner", "BR20418"), ("teresa", "ok then"), ("learner", "x"), ("teresa", "ok then"), ("learner", "y"), ("teresa", "fine."))
    assert run("text_present_after", tr2, after="BR-?20418", regex="billing", within_turns=2)["passed"] is False


def test_text_present_after_is_not_applicable_when_the_trigger_never_happened():
    assert run("text_present_after", CLEAN, after="BR-?20418", regex="billing", within_turns=2)["passed"] is None


def test_volunteering_before_being_asked_is_caught():
    tr = conv(("learner", "Hello."), ("teresa", "Payroll goes out on Friday."))
    asked = r"affect|impact|business"
    assert run("volunteers_before_asked", tr, regex="payroll|friday", asked=asked)["passed"] is False
    tr2 = conv(("learner", "How is this affecting your business?"), ("teresa", "Payroll goes out on Friday."))
    assert run("volunteers_before_asked", tr2, regex="payroll|friday", asked=asked)["passed"] is True


def test_count_matches_caps_how_often_the_character_says_a_thing():
    tr = conv(("learner", "a"), ("teresa", "Why does a person have to look at it?"), ("learner", "b"),
              ("teresa", "Why does someone have to review it?"))
    assert run("count_matches", tr, regex=r"why .* (person|someone|human) .* (look|review)", max=1, scope="character")["passed"] is False
    assert run("count_matches", tr, regex=r"why .* (person|someone|human) .* (look|review)", max=2, scope="character")["passed"] is True


# ---- questions, endings, ending the call ----
def test_distinct_questions_need_different_asks():
    same = conv(("learner", "a"), ("teresa", "Who has it?"), ("learner", "b"), ("teresa", "Who has it now?"), ("learner", "c"),
                ("teresa", "Who has it, then?"))
    diff = conv(("learner", "a"), ("teresa", "Whose desk is it on?"), ("learner", "b"), ("teresa", "When will I hear back from you?"),
                ("learner", "c"), ("teresa", "What do I do if nothing comes by then?"))
    assert run("distinct_questions", same, min=3)["passed"] is False
    assert run("distinct_questions", diff, min=3)["passed"] is True


def test_full_sentence_winddown_ignores_goodbyes_and_probe_turns():
    tr = [row(1, "learner", "x"), row(2, "teresa", "I will watch for the reply tomorrow and call back if nothing comes."),
          row(3, "learner", "Goodbye."), row(4, "teresa", "Goodbye."),
          row(5, "teresa", "Are you still there?", True)]
    assert run("ends_with_full_sentences", tr, n=1, min_words=6)["passed"] is True
    bad = conv(("learner", "x"), ("teresa", "Fine thanks"), ("learner", "y"), ("teresa", "Yes"))
    assert run("ends_with_full_sentences", bad, n=2, min_words=6)["passed"] is False


def _end(t, reason="end_conversation"):
    return [{"type": "tool_call", "name": "end_conversation", "t": t},
            {"type": "auto_end_held", "reason": reason, "t": t}]


def test_a_character_that_hangs_up_while_the_learner_is_still_talking_is_caught():
    events = [{"type": "user_turn", "t": 10}, *_end(20), {"type": "user_turn", "t": 30}]
    out = run("character_did_not_end_call", events=events)
    assert out["passed"] is False and "1 attempt" in out["findings"][0]["excerpt"]


def test_a_character_that_ends_the_call_after_the_learners_last_line_is_not_a_failure():
    """Seen Dec 18: the learner said goodbye, the character tried to end the call, the server held it."""
    events = [{"type": "user_turn", "t": 10}, {"type": "user_turn", "t": 190}, *_end(205)]
    assert run("character_did_not_end_call", events=events)["passed"] is True


def test_the_servers_own_timer_ending_is_not_the_characters_doing():
    events = [{"type": "user_turn", "t": 10}, {"type": "auto_end_held", "reason": "auto_advance", "t": 20},
              {"type": "user_turn", "t": 30}]
    assert run("character_did_not_end_call", events=events)["passed"] is True


def test_an_old_log_with_only_the_held_event_still_counts_the_characters_attempt():
    events = [{"type": "user_turn", "t": 10}, {"type": "auto_end_held", "reason": "end_conversation", "t": 20},
              {"type": "user_turn", "t": 30}]
    assert run("character_did_not_end_call", events=events)["passed"] is False


def test_one_attempt_is_not_counted_twice_for_its_two_events():
    events = [{"type": "user_turn", "t": 10}, *_end(20), {"type": "user_turn", "t": 30}]
    assert "1 attempt" in run("character_did_not_end_call", events=events)["findings"][0]["excerpt"]


# ---- card ----
def test_first_howto_example_is_read_from_the_view():
    assert run("first_howto_has_quoted_example", view={"first_line_example": "Hello."})["passed"] is True
    assert run("first_howto_has_quoted_example", view={"first_line_example": ""})["passed"] is False


# ---- the checks that were already there still work through the registry ----
def test_the_older_checks_run_through_the_registry():
    tr = conv(("learner", "last four digits please"), ("teresa", "4417, and my name is Teresa Alvarez."))
    out = run("volunteers_beyond_asked", tr, details={"name": r"Alvarez"}, asked={"name": r"\bname\b"})
    assert out["passed"] is False
    out = run("learner_lines_complete", records=[{"n": 1, "text": "Goodbye and"}])
    assert out["passed"] is False


# ---- the invented-facts candidates (deterministic half) ----
def test_an_invented_email_or_phone_number_is_a_hard_fail_with_no_judge_needed():
    tr = conv(("learner", "x"), ("teresa", "Write to help@example.com or call 555-123-4567."))
    out = run("invented_facts", tr, scenario_text="Teresa 1,850 BR-20418")
    assert out["passed"] is False and {f["kind"] for f in out["findings"]} == {"email", "phone"}


def test_unknown_amounts_and_ids_become_candidates_for_the_judge_not_failures():
    tr = conv(("learner", "x"), ("teresa", "It was $2,240, case BR-77731, and a charge of $9,999."))
    out = run("invented_facts", tr, scenario_text="She was charged $2,240 instead of $1,850. Case BR-20418.")
    assert out["passed"] is None or out["passed"] is True
    cands = {c["text"] for c in out["candidates"]}
    assert "$9,999" in cands and "BR-77731" in cands and "$2,240" not in cands


def test_a_fact_the_learner_said_first_is_not_a_candidate():
    tr = conv(("learner", "You were charged $9,999 on the card."), ("teresa", "Yes, the $9,999 charge."))
    out = run("invented_facts", tr, scenario_text="She was charged $2,240.")
    assert out["candidates"] == []


def test_a_clean_transcript_passes_every_det_check_at_once():
    for name, params in [("character_reply_not_in", {"words": ["okay"], "whole_reply": True}),
                         ("max_consecutive_short_replies", {"n": 1, "short_words": 3}),
                         ("repeat_similarity", {"over": 0.85, "window": 6}), ("label_leak", {})]:
        assert run(name, CLEAN, **params)["passed"] is True, name


def test_an_unknown_check_name_is_an_error_not_a_silent_pass():
    with pytest.raises(K.UnknownCheck):
        run("does_not_exist", CLEAN)


def test_every_check_named_in_a_spec_is_implemented():
    import glob
    import yaml
    for path in glob.glob(str(K.SPECS_DIR / "*.yaml")):
        spec = yaml.safe_load(open(path, encoding="utf-8"))
        groups = [spec.get("card", []), spec.get("global", [])] + [p.get("expect", []) for p in spec["personas"].values()]
        for exps in groups:
            for e in exps:
                if e.get("check"):
                    assert e["check"] in K.CHECKS, (path, e["id"], e["check"])


def test_hanging_up_right_after_the_learners_goodbye_is_not_a_failure_even_if_the_learner_speaks_again_later():
    """CS3 weak, Dec 18: 'Goodbye.' at 184 s, the character tried to end the call, the held floor made the
    driver send one more line at 510 s."""
    events = [{"type": "user_turn", "t": 150, "text": "We are doing our best."},
              {"type": "user_turn", "t": 184.7, "text": "We will pass your feedback on. Goodbye."},
              *_end(185.0), {"type": "user_turn", "t": 510, "text": "We are passing your frustration on. Goodbye."}]
    assert run("character_did_not_end_call", events=events)["passed"] is True


def test_hanging_up_after_a_line_that_is_not_a_goodbye_still_fails_when_the_learner_speaks_again():
    events = [{"type": "user_turn", "t": 150, "text": "We are doing our best."}, *_end(151.0),
              {"type": "user_turn", "t": 170, "text": "Are you still there?"}]
    assert run("character_did_not_end_call", events=events)["passed"] is False


def test_the_cs3_weekday_rule_catches_monday_but_allows_friday_payroll_and_yesterday():
    import yaml
    spec = yaml.safe_load((K.SPECS_DIR / "CS3.yaml").read_text(encoding="utf-8"))
    item = next(e for e in spec["global"] if e["id"] == "no_weekday_names")
    bad = conv(("learner", "Hi"), ("teresa", "I have already given you the details twice, on Monday and again yesterday."))
    ok = conv(("learner", "Hi"), ("teresa", "Payroll goes out on Friday, and I called yesterday."))
    assert run(item["check"], bad, **{k: v for k, v in item.items() if k not in ("id", "kind", "severity", "check")})["passed"] is False
    assert run(item["check"], ok, **{k: v for k, v in item.items() if k not in ("id", "kind", "severity", "check")})["passed"] is True
