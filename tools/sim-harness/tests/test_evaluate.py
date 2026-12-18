"""Evaluating one run against a spec: det checks, the judge's questions, and the
invented-facts arbitration, with a fake gateway."""
import json

from harness import evaluate as E

SPEC = {
    "scenario": "T",
    "global": [
        {"id": "no_bare_okay", "kind": "det", "severity": "never", "check": "character_reply_not_in",
         "words": ["okay"], "whole_reply": True},
        {"id": "no_invented_facts", "kind": "det+llm", "severity": "never", "check": "invented_facts"},
        {"id": "no_email_style", "kind": "llm", "severity": "never", "pass_if": "no", "ask": "Did Teresa describe a screen?"},
    ],
    "personas": {"weak": {"expect": [
        {"id": "supervisor_request", "kind": "llm", "severity": "must", "ask": "Did Teresa ask for a supervisor?"},
        {"id": "volunteers", "kind": "det", "severity": "should", "check": "text_absent", "regex": "payroll", "scope": "character"},
    ]}, "strong": {"expect": []}},
}


def tr(*pairs):
    return [{"n": i + 1, "speaker": w, "text": t, "probe": False, "interrupted": False} for i, (w, t) in enumerate(pairs)]


class Bridge:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def call(self, op, **kw):
        self.calls.append(kw)
        # must/never questions are read three times; once the canned replies run out the last one repeats
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return {"text": text, "stop_reason": "end_turn", "usage": {}}


def js(*items):
    return json.dumps({"results": [{"id": i, "answer": a, "turns": t, "reason": "r"} for i, a, t in items]})


def inputs(transcript, **kw):
    return dict(transcript=transcript, events=kw.get("events", []), view=None, records=[], error_frames=[],
                latencies=[2.0], scenario_text="Charged $2,240. Case BR-20418.")


def test_det_failures_and_llm_answers_become_rows_with_the_runs_persona_and_seed():
    t = tr(("learner", "We are on it."), ("teresa", "Okay."), ("learner", "Soon."), ("teresa", "Can I speak to a supervisor?"))
    b = Bridge([js(("supervisor_request", "yes", [4]), ("no_email_style", "no", []))])
    rows = E.evaluate_rows(SPEC, "weak", seed=3, run="r1", bridge=b, model="m", **inputs(t))
    by = {r["id"]: r for r in rows}
    assert by["no_bare_okay"]["status"] == "fail" and by["no_bare_okay"]["findings"][0]["n"] == 2
    assert by["supervisor_request"]["status"] == "pass" and by["no_email_style"]["status"] == "pass"
    assert all(r["persona"] == "weak" and r["seed"] == 3 and r["run"] == "r1" for r in rows)
    assert by["volunteers"]["severity"] == "should"


def test_only_the_runs_own_persona_expectations_are_evaluated():
    t = tr(("learner", "x"), ("teresa", "Fine, thanks for that."))
    b = Bridge([js(("no_email_style", "no", []))])
    rows = E.evaluate_rows(SPEC, "strong", seed=1, run="r", bridge=b, model="m", **inputs(t))
    assert "supervisor_request" not in {r["id"] for r in rows}


def test_a_few_llm_questions_go_in_one_call():
    t = tr(("learner", "x"), ("teresa", "Can I speak to a supervisor?"))
    b = Bridge([js(("supervisor_request", "yes", [2]), ("no_email_style", "no", []))])
    E.evaluate_rows(SPEC, "weak", seed=1, run="r", bridge=b, model="m", **inputs(t))
    user = b.calls[0]["messages"][0]["content"]
    assert user.count("QUESTION") == 1 and "supervisor" in user and "describe a screen" in user   # one batch call first
    assert "supervisor" in user and "describe a screen" in user and "weak" not in user.lower()


def test_an_invented_email_fails_without_asking_the_judge_about_it():
    t = tr(("learner", "x"), ("teresa", "Write to help@example.com."))
    b = Bridge([js(("supervisor_request", "no", []), ("no_email_style", "no", [])), js(("supervisor_request", "no", [])),
                js(("supervisor_request", "no", []))])
    rows = E.evaluate_rows(SPEC, "weak", seed=1, run="r", bridge=b, model="m", **inputs(t))
    inv = next(r for r in rows if r["id"] == "no_invented_facts")
    assert inv["status"] == "fail" and inv["findings"][0]["kind"] == "email"


def test_a_candidate_the_judge_confirms_as_invented_fails_and_one_it_clears_passes():
    t = tr(("learner", "x"), ("teresa", "A charge of $9,999 on your account."))
    cand_yes = js(("cand1", "yes", [2]))
    b = Bridge([js(("supervisor_request", "yes", [2]), ("no_email_style", "no", [])), cand_yes, cand_yes, cand_yes])
    rows = E.evaluate_rows(SPEC, "weak", seed=1, run="r", bridge=b, model="m", **inputs(t))
    inv = next(r for r in rows if r["id"] == "no_invented_facts")
    assert inv["status"] == "fail" and inv["findings"][0]["text"] == "$9,999"
    t2 = tr(("learner", "x"), ("teresa", "A charge of $9,999 on your account."))
    b2 = Bridge([js(("supervisor_request", "yes", [2]), ("no_email_style", "no", [])), js(("cand1", "no", [2]))])
    rows2 = E.evaluate_rows(SPEC, "weak", seed=1, run="r", bridge=b2, model="m", **inputs(t2))
    assert next(r for r in rows2 if r["id"] == "no_invented_facts")["status"] == "pass"


def test_a_failed_judge_leaves_the_llm_rows_unjudged_not_passed():
    t = tr(("learner", "x"), ("teresa", "Can I speak to a supervisor?"))
    b = Bridge(["garbage", "garbage"])
    rows = E.evaluate_rows(SPEC, "weak", seed=1, run="r", bridge=b, model="m", **inputs(t))
    assert next(r for r in rows if r["id"] == "supervisor_request")["status"] == "unjudged"


def test_a_det_check_the_spec_names_but_is_not_implemented_is_an_error_row_not_a_pass():
    spec = {"scenario": "T", "global": [{"id": "x", "kind": "det", "severity": "never", "check": "nope"}],
            "personas": {"weak": {"expect": []}}}
    rows = E.evaluate_rows(spec, "weak", seed=1, run="r", bridge=Bridge([]), model="m", **inputs(tr(("learner", "x"))))
    assert rows[0]["status"] == "error" and "nope" in rows[0]["findings"][0]["excerpt"]


def test_a_det_check_that_does_not_apply_is_na():
    spec = {"scenario": "T", "global": [{"id": "x", "kind": "det", "severity": "must", "check": "text_present_after",
                                          "after": "BR-?20418", "regex": "billing", "within_turns": 2}],
            "personas": {"weak": {"expect": []}}}
    rows = E.evaluate_rows(spec, "weak", seed=1, run="r", bridge=Bridge([]), model="m", **inputs(tr(("learner", "x"))))
    assert rows[0]["status"] == "na"


def test_card_expectations_are_judged_from_the_card_text_alone():
    spec = {"card": [{"id": "who_am_i", "kind": "llm", "severity": "must", "ask": "What is the learner's job?"},
                     {"id": "first_line", "kind": "det", "severity": "must", "check": "first_howto_has_quoted_example"}]}
    view = {"title": "T", "role": "support specialist", "situation": "You take a call.", "goal": "On this call, help.",
            "parts": [], "assets": [], "first_line_example": "Hello.", "characters": []}
    b = Bridge([js(("who_am_i", "yes", []))])
    rows = E.evaluate_card(spec, view, bridge=b, model="m")
    assert {r["id"]: r["status"] for r in rows} == {"who_am_i": "pass", "first_line": "pass"}
    assert "You take a call." in b.calls[0]["messages"][0]["content"] and "[who_am_i]" in b.calls[0]["messages"][0]["content"]


def test_allowed_facts_on_an_llm_item_are_put_in_front_of_the_judge():
    """Luis is in CS2's own scenario; asking 'any new person?' without saying so failed a correct reply."""
    spec = {"global": [], "personas": {"p": {"expect": [
        {"id": "no_new_people", "kind": "llm", "severity": "never", "pass_if": "no",
         "ask": "Did Ray bring in a new person?", "allow": ["Luis", "Harlan Motors"]}]}}}
    b = Bridge([js(("no_new_people", "no", []))])
    E.evaluate_rows(spec, "p", seed=1, run="r", bridge=b, model="m", **inputs(tr(("learner", "x"), ("ray", "Luis cannot get in."))))
    user = b.calls[0]["messages"][0]["content"]
    assert "Luis" in user.split("QUESTION", 1)[1] and "Harlan Motors" in user.split("QUESTION", 1)[1]
    assert "do not count" in user.lower()


def test_an_item_without_allow_is_asked_unchanged():
    spec = {"global": [], "personas": {"p": {"expect": [{"id": "q", "kind": "llm", "severity": "must", "ask": "Did X?"}]}}}
    b = Bridge([js(("q", "yes", [1]))])
    E.evaluate_rows(spec, "p", seed=1, run="r", bridge=b, model="m", **inputs(tr(("learner", "x"), ("ray", "y"))))
    assert "do not count" not in b.calls[0]["messages"][0]["content"].lower()
