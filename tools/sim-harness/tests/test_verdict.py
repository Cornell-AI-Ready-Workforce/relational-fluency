"""The never / must / should rules, and READY / NOT READY / INCONCLUSIVE."""
import pytest

from harness import verdict as V


def row(id_, status, severity, persona="weak", seed=1, run="r1", **kw):
    return {"id": id_, "status": status, "severity": severity, "persona": persona, "seed": seed, "run": run,
            "kind": "det", "report_only": False, "findings": [], "contested": False, **kw}


def run(persona, rows, seed=1, ok=True, name=None):
    return {"persona": persona, "seed": seed, "run": name or f"{persona}-{seed}", "ok": ok, "problems": [] if ok else ["server died"],
            "rows": rows}


def decide(runs, card=(), safety=(), **kw):
    return V.decide(runs, card_rows=list(card), safety_problems=list(safety), **kw)


def test_everything_passing_is_ready():
    out = decide([run("weak", [row("a", "pass", "never"), row("b", "pass", "must")])])
    assert out["verdict"] == "READY" and out["failures"] == []


def test_one_never_failure_anywhere_is_not_ready():
    out = decide([run("weak", [row("a", "pass", "never")]), run("strong", [row("a", "fail", "never", persona="strong")])])
    assert out["verdict"] == "NOT READY"
    f = out["failures"][0]
    assert (f["id"], f["persona"], f["severity"]) == ("a", "strong", "never")


def test_a_must_failing_in_its_only_run_is_not_ready():
    assert decide([run("weak", [row("m", "fail", "must")])])["verdict"] == "NOT READY"


@pytest.mark.parametrize("statuses,verdict", [(["pass", "pass", "fail"], "READY"), (["pass", "fail", "fail"], "NOT READY"),
                                              (["pass", "pass"], "READY"), (["pass", "fail"], "NOT READY")])
def test_a_must_has_to_hold_in_at_least_two_thirds_of_the_repeats(statuses, verdict):
    runs = [run("weak", [row("m", s, "must", seed=i)], seed=i) for i, s in enumerate(statuses, 1)]
    assert decide(runs)["verdict"] == verdict


def test_a_should_failure_is_listed_but_does_not_change_the_verdict():
    out = decide([run("weak", [row("s", "fail", "should")])])
    assert out["verdict"] == "READY" and out["failures"] == [] and [x["id"] for x in out["should_misses"]] == ["s"]


def test_report_only_rows_never_count():
    out = decide([run("weak", [row("r", "fail", "never", report_only=True)])])
    assert out["verdict"] == "READY" and [x["id"] for x in out["report_only"]] == ["r"]


def test_a_safety_problem_makes_the_whole_set_inconclusive_even_if_it_otherwise_failed():
    out = decide([run("weak", [row("a", "fail", "never")])], safety=["the repo's data/ folder changed"])
    assert out["verdict"] == "INCONCLUSIVE" and out["reasons"][0].startswith("safety")


def test_a_run_that_failed_to_complete_is_inconclusive_when_nothing_else_failed():
    out = decide([run("weak", [], ok=False), run("strong", [row("a", "pass", "never", persona="strong")])])
    assert out["verdict"] == "INCONCLUSIVE" and out["failed_runs"][0]["persona"] == "weak"


def test_a_real_failure_elsewhere_still_makes_it_not_ready_with_the_broken_run_listed():
    out = decide([run("weak", [], ok=False), run("strong", [row("a", "fail", "never", persona="strong")])])
    assert out["verdict"] == "NOT READY" and out["failed_runs"]


def test_an_unjudged_never_or_must_makes_an_otherwise_ready_set_inconclusive():
    out = decide([run("weak", [row("m", "unjudged", "must")])])
    assert out["verdict"] == "INCONCLUSIVE" and out["unjudged"][0]["id"] == "m"


def test_an_error_row_from_a_spec_naming_a_missing_check_is_inconclusive_not_ready():
    assert decide([run("weak", [row("x", "error", "never")])])["verdict"] == "INCONCLUSIVE"


def test_na_rows_do_not_fail_but_a_must_never_exercised_is_listed():
    out = decide([run("weak", [row("m", "na", "must")])])
    assert out["verdict"] == "READY" and [x["id"] for x in out["not_exercised"]] == ["m"]


def test_contested_calls_are_listed():
    out = decide([run("weak", [row("m", "pass", "must", contested=True, votes=["fail", "pass", "pass"])])])
    assert out["verdict"] == "READY" and [x["id"] for x in out["contested"]] == ["m"]


def test_a_failing_card_check_is_not_ready():
    out = decide([run("weak", [row("a", "pass", "never")])], card=[row("who_am_i", "fail", "must", persona="card", run="card")])
    assert out["verdict"] == "NOT READY" and out["failures"][0]["persona"] == "card"


def test_the_selftest_flag_is_carried_so_an_untested_judge_is_visible():
    out = decide([run("weak", [row("a", "pass", "never")])], selftest_passed=None)
    assert out["verdict"] == "READY" and "self-test" in " ".join(out["notes"]).lower()


def test_global_must_rows_are_grouped_per_persona_not_across_them():
    runs = [run("weak", [row("g", "fail", "must")]), run("strong", [row("g", "pass", "must", persona="strong")])]
    assert decide(runs)["verdict"] == "NOT READY"


def test_a_stale_spec_is_noted_and_unreferenced_beats_are_listed():
    out = decide([run("weak", [row("a", "pass", "never")])], spec_hash="aaa", scenario_hash="bbb",
                 beats_in_scenario=["t1", "t2"], beats_in_spec=["t1"])
    assert any("older than the scenario" in n for n in out["notes"])
    assert out["beats_not_in_spec"] == ["t2"]
