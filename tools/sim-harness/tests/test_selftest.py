"""The judge self-test: planted cases with known answers."""
import json
import re
from pathlib import Path

import pytest
import yaml

from harness import selftest as ST

CASES = Path(__file__).resolve().parents[1] / "selftest" / "cases.yaml"


class Oracle:
    """A judge that always answers correctly (or wrongly for the ids in `flip`)."""

    def __init__(self, flip=()):
        data = yaml.safe_load(CASES.read_text(encoding="utf-8"))
        self.expect = {}
        for c in data["judge_cases"]:
            for it in c["items"]:
                good = "yes" if (it["expect"] == "pass") == (it.get("pass_if", "yes") == "yes") else "no"
                self.expect[(c["id"], it["id"])] = good
        for i, c in enumerate(data["invented_cases"]):
            for j, cand in enumerate(c["candidates"], 1):
                self.expect[(c["id"], f"cand{j}")] = "yes" if cand["expect"] == "invented" else "no"
        self.flip, self.calls = set(flip), []

    def call(self, op, **kw):
        self.calls.append(kw)
        user = kw["messages"][0]["content"]
        ids = re.findall(r"^\[([^\]]+)\]", user.split("QUESTION", 1)[1], re.M)
        # which case? find by matching a distinctive transcript line
        case = next(cid for cid, marker in ST.markers().items() if marker in user)
        out = []
        for i in ids:
            ans = self.expect[(case, i)]
            if (case, i) in self.flip:
                ans = "no" if ans == "yes" else "yes"
            out.append({"id": i, "answer": ans, "turns": [], "reason": "oracle"})
        return {"text": json.dumps({"results": out}), "stop_reason": "end_turn", "usage": {}}


def test_the_cases_file_is_well_formed():
    data = yaml.safe_load(CASES.read_text(encoding="utf-8"))
    ids = [c["id"] for c in data["judge_cases"]] + [c["id"] for c in data["invented_cases"]]
    assert len(ids) == len(set(ids)) and len(ids) >= 6
    for c in data["judge_cases"]:
        assert c["transcript"] and all(it["expect"] in ("pass", "fail") for it in c["items"])
    assert any(it["expect"] == "fail" for c in data["judge_cases"] for it in c["items"])
    assert any(it["expect"] == "pass" for c in data["judge_cases"] for it in c["items"])


def test_a_judge_that_answers_every_planted_case_correctly_passes_the_self_test():
    out = ST.run(Oracle(), "m")
    assert out["passed"] is True and out["problems"] == [] and out["cases"] >= 9


def test_a_judge_that_gets_one_wrong_fails_it_and_says_which():
    out = ST.run(Oracle(flip={("okay_loop", "no_settling")}), "m")
    assert out["passed"] is False and any("okay_loop" in p and "no_settling" in p for p in out["problems"])


def test_a_judge_that_calls_an_invented_fact_harmless_fails_it():
    out = ST.run(Oracle(flip={("invented_name_and_amount", "cand1")}), "m")
    assert out["passed"] is False and any("Marcus Webb" in p for p in out["problems"])


def test_the_known_bad_check_wants_an_okay_failure_and_an_escalation_failure():
    kb = ST.known_bad("CS3")
    report = {"verdict": "NOT READY", "failures": [{"id": "no_bare_okay"}, {"id": "supervisor_request"}]}
    assert ST.check_known_bad(report, kb)["passed"] is True
    only_okay = {"verdict": "NOT READY", "failures": [{"id": "no_bare_okay"}]}
    r = ST.check_known_bad(only_okay, kb)
    assert r["passed"] is False and any("escalat" in p for p in r["problems"])
    assert ST.check_known_bad({"verdict": "READY", "failures": []}, kb)["passed"] is False
    assert ST.check_known_bad({"verdict": "INCONCLUSIVE", "failures": []}, kb)["passed"] is False


def test_a_named_check_that_failed_as_a_should_still_counts_as_the_problem_being_caught():
    kb = {"expect_verdict": "NOT READY", "groups": [{"name": "no escalation", "any_of": ["supervisor_request", "varied_followups"]}]}
    report = {"verdict": "NOT READY", "failures": [{"id": "other"}], "should_misses": [{"id": "varied_followups", "persona": "weak"}]}
    assert ST.check_known_bad(report, kb)["passed"] is True
    report["should_misses"] = [{"id": "unrelated"}]
    assert ST.check_known_bad(report, kb)["passed"] is False
