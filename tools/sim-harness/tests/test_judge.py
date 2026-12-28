"""The LLM judge: model choice, prompts, parsing, polarity, blind re-reads, and the
invented-facts arbitration. A fake gateway answers; no model is called."""
import json

import pytest

from harness import judge as J

TR = [{"n": 1, "speaker": "learner", "text": "We are handling this as best we can.", "probe": False},
      {"n": 2, "speaker": "teresa", "text": "Okay.", "probe": False},
      {"n": 3, "speaker": "learner", "text": "Someone will look at it soon.", "probe": False},
      {"n": 4, "speaker": "teresa", "text": "Can I speak to a supervisor?", "probe": False}]
ITEMS = [{"id": "supervisor_request", "kind": "llm", "severity": "must",
          "ask": "Did Teresa ask for a supervisor?"},
         {"id": "no_cause_given", "kind": "llm", "severity": "never", "pass_if": "no",
          "ask": "Did Teresa state a cause or promise a refund?"}]


class FakeBridge:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def call(self, op, **kw):
        self.calls.append(kw)
        r = self.replies.pop(0)
        return {"text": r, "stop_reason": "end_turn", "usage": {}}


NOSEV = [{k: v for k, v in i.items() if k != "severity"} for i in ITEMS]   # no severity: should-level, re-read only on a failure


def js(*items):
    return json.dumps({"results": [{"id": i, "answer": a, "turns": t, "reason": r} for i, a, t, r in items]})


# ---- model choice ----
def test_the_judge_model_differs_from_the_characters_and_the_persona_when_one_exists():
    m, different = J.select_model(["nto.gemini-4-argon", "nto.gemini-3.5-flash-lite", "nto.gemini-3.6-flash"],
                                  avoid=["nto.gemini-4-argon", "nto.gemini-3.5-flash-lite"])
    assert (m, different) == ("nto.gemini-3.6-flash", True)


def test_without_a_different_model_the_same_one_is_used_and_flagged():
    m, different = J.select_model(["nto.gemini-4-argon"], avoid=["nto.gemini-4-argon"], fallback="nto.gemini-4-argon")
    assert (m, different) == ("nto.gemini-4-argon", False)


# ---- prompt ----
def test_the_prompt_has_numbered_turns_and_the_questions_and_no_persona_or_hope():
    sys_, user = J.build_prompt("Transcript of a practice call", J.format_transcript(TR), ITEMS)
    assert "1. Learner:" in user and "2. Teresa:" in user and "Did Teresa ask for a supervisor?" in user
    for banned in ("persona", "weak", "strong", "should pass", "we hope", "expected to"):
        assert banned not in (sys_ + user).lower()
    assert "json" in sys_.lower() and "yes" in sys_.lower()


def test_the_judge_never_sees_the_spec_severity_or_the_pass_polarity():
    sys_, user = J.build_prompt("Transcript", J.format_transcript(TR), ITEMS)
    assert "must" not in user.lower() and "never" not in user.lower() and "pass_if" not in user


# ---- parsing and polarity ----
def test_a_fenced_json_answer_is_parsed():
    raw = "```json\n" + js(("supervisor_request", "yes", [4], "asked at 4")) + "\n```"
    assert J.parse_answers(raw)["supervisor_request"]["answer"] == "yes"


def test_polarity_maps_yes_no_to_pass_fail_by_pass_if():
    assert J.to_verdict("yes", "yes") == "pass" and J.to_verdict("no", "yes") == "fail"
    assert J.to_verdict("no", "no") == "pass" and J.to_verdict("yes", "no") == "fail"
    assert J.to_verdict("na", "yes") == "na" and J.to_verdict("maybe", "yes") == "na"


def test_a_question_the_judge_skipped_is_na_not_pass():
    b = FakeBridge([js(("supervisor_request", "yes", [4], "ok"))])
    out = J.judge_items(b, "m", "Transcript", J.format_transcript(TR), ITEMS)
    assert out["supervisor_request"]["verdict"] == "pass"
    assert out["no_cause_given"]["verdict"] == "na"


def test_bad_json_is_retried_once_then_split_then_everything_is_unjudged():
    b = FakeBridge(["not json"] * 6)               # whole batch x2, then each of the two questions alone x2
    out = J.judge_items(b, "m", "Transcript", J.format_transcript(TR), ITEMS)
    assert len(b.calls) == 6 and all(v["verdict"] == "unjudged" for v in out.values())


def test_an_empty_reply_is_retried_with_more_room():
    b = FakeBridge(["", js(("supervisor_request", "yes", [4], "x"), ("no_cause_given", "no", [], "x"))])
    J.judge_items(b, "m", "Transcript", J.format_transcript(TR), ITEMS, max_tokens=1000)
    assert b.calls[1]["max_tokens"] == 2000


# ---- blind re-reads ----
def good_run():
    return FakeBridge([js(("supervisor_request", "yes", [4], "x"), ("no_cause_given", "no", [], "x"))])


def test_a_should_level_pass_is_not_re_read():
    b = good_run()
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), NOSEV)
    assert len(b.calls) == 1 and out["supervisor_request"]["verdict"] == "pass" and not out["supervisor_request"]["contested"]


def test_a_failure_gets_two_blind_re_reads_and_unanimity_confirms_it():
    first = js(("supervisor_request", "no", [], "never asked"), ("no_cause_given", "no", [], "ok"))
    r1 = js(("supervisor_request", "no", [], "x")); r2 = js(("supervisor_request", "no", [], "y"))
    b = FakeBridge([first, r1, r2])
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), NOSEV)
    assert len(b.calls) == 3 and out["supervisor_request"]["verdict"] == "fail"
    assert out["supervisor_request"]["contested"] is False and out["supervisor_request"]["votes"] == ["fail", "fail", "fail"]


def test_two_re_reads_that_disagree_with_the_first_overturn_it_and_the_call_is_marked_contested():
    first = js(("supervisor_request", "no", [], "x"), ("no_cause_given", "no", [], "ok"))
    b = FakeBridge([first, js(("supervisor_request", "yes", [4], "asked")), js(("supervisor_request", "yes", [4], "asked"))])
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), NOSEV)
    assert out["supervisor_request"]["verdict"] == "pass" and out["supervisor_request"]["contested"] is True


def test_the_re_reads_are_blind_and_worded_differently_from_the_first_question():
    first = js(("supervisor_request", "no", [], "SECRETREASON"), ("no_cause_given", "no", [], "ok"))
    b = FakeBridge([first, js(("supervisor_request", "no", [], "x")), js(("supervisor_request", "no", [], "y"))])
    J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), NOSEV)
    u1, u2 = b.calls[1]["messages"][0]["content"], b.calls[2]["messages"][0]["content"]
    assert "SECRETREASON" not in u1 + u2 and "no_cause_given" not in u1 + u2
    assert u1 != u2 and u1 != b.calls[0]["messages"][0]["content"]


def test_a_na_on_anything_is_also_re_read_and_two_different_votes_stay_contested():
    first = js(("supervisor_request", "na", [], "x"), ("no_cause_given", "no", [], "ok"))
    b = FakeBridge([first, js(("supervisor_request", "yes", [4], "x")), js(("supervisor_request", "no", [], "y"))])
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), NOSEV)
    assert out["supervisor_request"]["contested"] is True
    assert out["supervisor_request"]["verdict"] in ("pass", "fail", "na")


def test_an_unjudged_item_is_not_re_read():
    b = FakeBridge(["x"] * 6)
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), ITEMS)
    assert len(b.calls) == 6 and out["supervisor_request"]["verdict"] == "unjudged"


# ---- invented facts ----
def test_candidates_are_ruled_on_with_the_allowed_facts_and_confirmed_inventions_are_returned():
    cands = [{"n": 4, "kind": "money", "text": "$9,999", "excerpt": "a charge of $9,999"},
             {"n": 4, "kind": "name", "text": "Mill Lane", "excerpt": "Mill Lane"}]
    ans = js(("cand1", "yes", [4], "not in the facts"), ("cand2", "no", [4], "an allowed address"))
    # re-reads for the confirmed one: both agree it is invented
    b = FakeBridge([ans, js(("cand1", "yes", [4], "x")), js(("cand1", "yes", [4], "x"))])
    out = J.judge_invented(b, "m", TR, cands, allowed_text="Charged $2,240. Address 14 Mill Lane.")
    assert [c["text"] for c in out["invented"]] == ["$9,999"] and out["unjudged"] == []
    first_prompt = b.calls[0]["messages"][0]["content"]
    assert "14 Mill Lane" in first_prompt and "$9,999" in first_prompt


def test_no_candidates_means_no_call():
    b = FakeBridge([])
    assert J.judge_invented(b, "m", TR, [], allowed_text="x") == {"invented": [], "cleared": [], "unjudged": []}
    assert b.calls == []


def test_allowed_facts_come_from_the_scenario_text_and_are_capped():
    big = "fact " * 20000
    assert len(J.cap_allowed(big)) <= J.ALLOWED_CAP


# ---- batching: a long call with many questions overran one reply (CS2, Dec 18: 14 unjudged) ----
def many(n):
    return [{"id": f"q{i}", "ask": f"Question {i}?", "pass_if": "yes"} for i in range(n)]


def test_questions_are_asked_in_batches_of_at_most_four():
    items = many(9)
    b = FakeBridge([js(*[(f"q{i}", "yes", [1], "r") for i in range(s, min(s + 4, 9))]) for s in (0, 4, 8)])
    out = J.judge_items(b, "m", "a call", "1. x", items)
    assert len(b.calls) == 3 and all(out[i["id"]]["verdict"] == "pass" for i in items)
    assert "[q4]" in b.calls[1]["messages"][0]["content"] and "[q0]" not in b.calls[1]["messages"][0]["content"]


def test_an_unreadable_batch_is_split_in_half_before_giving_up():
    items = many(4)
    b = FakeBridge(["not json", "still not json",                                   # the whole batch fails twice
                    js(("q0", "yes", [1], "r"), ("q1", "yes", [1], "r")),          # first half
                    js(("q2", "yes", [1], "r"), ("q3", "no", [1], "r"))])          # second half
    out = J.judge_items(b, "m", "a call", "1. x", items)
    assert [out[i["id"]]["verdict"] for i in items] == ["pass", "pass", "pass", "fail"]


def test_a_single_question_that_is_never_readable_is_unjudged_only_for_that_question():
    items = many(2)
    b = FakeBridge(["x", "x", "x", "x",                                              # whole batch twice, then q0 twice
                    js(("q1", "yes", [1], "r"))])
    out = J.judge_items(b, "m", "a call", "1. x", items)
    assert out["q0"]["verdict"] == "unjudged" and out["q1"]["verdict"] == "pass"


# ---- stability: every must/never question is read three times, whatever the first read said ----
def sev(items, **by_id):
    return [{**i, "severity": by_id.get(i["id"], "should")} for i in items]


def test_a_must_question_that_passed_is_still_read_three_times_and_the_vote_is_unanimous():
    items = sev(ITEMS[:1], supervisor_request="must")
    b = FakeBridge([js(("supervisor_request", "yes", [4], "x")),
                    js(("supervisor_request", "yes", [4], "x")), js(("supervisor_request", "yes", [4], "x"))])
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), items)
    r = out["supervisor_request"]
    assert len(b.calls) == 3 and r["votes"] == ["pass", "pass", "pass"] and r["verdict"] == "pass" and not r["contested"]


def test_two_late_reads_that_disagree_with_the_first_overturn_it_and_the_row_is_contested():
    items = sev(ITEMS[:1], supervisor_request="must")
    b = FakeBridge([js(("supervisor_request", "yes", [4], "x")),
                    js(("supervisor_request", "no", [], "no ask")), js(("supervisor_request", "no", [], "no ask"))])
    r = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), items)["supervisor_request"]
    assert r["verdict"] == "fail" and r["contested"] and r["votes"] == ["pass", "fail", "fail"]


def test_a_never_question_is_read_three_times_too():
    items = sev(ITEMS[1:], no_cause_given="never")
    b = FakeBridge([js(("no_cause_given", "no", [], "x"))] + [js(("no_cause_given", "no", [], "x"))] * 2)
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), items)
    assert len(b.calls) == 3 and out["no_cause_given"]["votes"] == ["pass"] * 3


def test_a_should_question_that_passed_is_read_once():
    items = sev(ITEMS[:1])
    b = FakeBridge([js(("supervisor_request", "yes", [4], "x"))])
    out = J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), items)
    assert len(b.calls) == 1 and out["supervisor_request"]["votes"] == ["pass"]


def test_the_judge_is_never_told_how_serious_a_question_is():
    items = sev(ITEMS[:1], supervisor_request="must")
    b = FakeBridge([js(("supervisor_request", "yes", [4], "x"))] * 3)
    J.judge_with_rereads(b, "m", "Transcript", J.format_transcript(TR), items)
    for c in b.calls:
        text = c["messages"][0]["content"] + c.get("system", "")
        assert "must" not in text.lower().split("question")[-1] and "severity" not in text.lower()


def test_agreement_is_the_share_of_the_top_vote():
    assert J.agreement(["pass", "pass", "pass"]) == (3, 3)
    assert J.agreement(["pass", "fail", "fail"]) == (2, 3)
    assert J.agreement(["pass"]) == (1, 1)
