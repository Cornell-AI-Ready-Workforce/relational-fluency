"""The report: excerpts, the markdown a person reads, and the JSON a script reads."""
import json

from harness import report as R

TR = [{"n": i, "speaker": "learner" if i % 2 else "teresa", "text": f"line {i}", "probe": False} for i in range(1, 11)]


def test_an_excerpt_is_two_turns_either_side_with_speaker_labels():
    ex = R.excerpt(TR, 5)
    assert [x["n"] for x in ex] == [3, 4, 5, 6, 7]
    assert ex[2] == {"n": 5, "speaker": "Learner", "text": "line 5", "focus": True}
    assert ex[1]["speaker"] == "Teresa" and ex[1]["focus"] is False


def test_an_excerpt_at_the_edges_is_clipped():
    assert [x["n"] for x in R.excerpt(TR, 1)] == [1, 2, 3]
    assert [x["n"] for x in R.excerpt(TR, 10)] == [8, 9, 10]


def test_no_turn_number_gives_the_last_turns_of_the_call():
    assert [x["n"] for x in R.excerpt(TR, None)] == [8, 9, 10]


def test_a_missing_turn_number_gives_the_nearest_end():
    assert R.excerpt(TR, 99)[-1]["n"] == 10


def base():
    fail_row = {"id": "no_bare_okay", "persona": "weak", "seed": 4, "run": "weak-s4", "severity": "never",
                "kind": "det", "status": "fail", "why": "a 'never' check failed", "contested": False, "reason": "",
                "ask": None, "check": "character_reply_not_in", "turns": [],
                "findings": [{"n": 4, "excerpt": "line 4"}], "votes": None}
    return {
        "scenario": "CS3", "set": "CS3-quick-20261218T000000Z", "mode": "quick", "label": "local working tree",
        "scenario_sha256": "a" * 64, "spec_sha256": "b" * 64, "judge_model": "nto.gemini-3.6-flash",
        "judge_differs": True, "persona_model": "nto.gemini-3.5-flash-lite", "wall_s": 842.0,
        "decision": {"verdict": "NOT READY", "reasons": [], "failures": [fail_row], "should_misses": [], "report_only": [],
                     "contested": [], "unjudged": [], "errors": [], "not_exercised": [], "failed_runs": [], "notes": ["n1"],
                     "beats_not_in_spec": ["t9"]},
        "runs": [{"persona": "weak", "seed": 4, "run": "weak-s4", "ok": True, "problems": [], "beats_fired": ["t1", "t2"],
                  "turns": 12, "latency_s": {"p50": 2.0, "p90": 2.4}, "probe_turns": 2,
                  "counts": {"pass": 5, "fail": 1, "na": 0}, "transcript": TR}],
        "safety": {"ok": True, "problems": [], "archive_off": True, "aws_free_env": True},
        "cost": {"measured": {"gateway_key_spend_usd": {"before": 1.0, "after": 1.0, "delta": 0.0, "settled": True},
                              "persona_llm": {"calls": 10, "input_tokens": 9000, "output_tokens": 200},
                              "voice_characters": {"before": 100, "after": 400, "delta": 300}},
                 "judge": {"calls": 12, "input_tokens": 30000, "output_tokens": 900},
                 "not_measured": ["the server's own gateway calls"]},
        "selftest": {"passed": True, "cases": 4},
    }


def test_markdown_leads_with_the_verdict_and_shows_each_failure_with_persona_seed_and_excerpt():
    md = R.render_markdown(base())
    assert md.splitlines()[0].startswith("# CS3 readiness")
    assert "NOT READY" in md.split("## Failures")[0]
    f = md.split("## Failures")[1]
    for needle in ("no_bare_okay", "weak", "seed 4", "weak-s4", "turn 4", "**Learner**", "line 4", "never"):
        assert needle in f, needle


def test_markdown_has_the_header_runs_table_safety_and_cost_blocks():
    md = R.render_markdown(base())
    for needle in ("a" * 8, "b" * 8, "nto.gemini-3.6-flash", "a different model", "## Runs", "weak-s4", "p50 2.0", "## Safety",
                   "archiving off", "## Cost", "300", "not measured", "self-test passed", "t9"):
        assert needle.lower() in md.lower(), needle


def test_markdown_for_ready_says_so_and_has_no_failure_section_body():
    d = base()
    d["decision"].update(verdict="READY", failures=[])
    md = R.render_markdown(d)
    assert "READY" in md.splitlines()[2] or "READY" in md.splitlines()[1]
    assert "No failures" in md


def test_inconclusive_lists_why_and_the_failed_runs_to_rerun():
    d = base()
    d["decision"].update(verdict="INCONCLUSIVE", failures=[], reasons=["safety: the repo changed"],
                         failed_runs=[{"persona": "weak", "seed": 4, "run": "weak-s4", "problems": ["server died"]}])
    md = R.render_markdown(d)
    assert "INCONCLUSIVE" in md and "the repo changed" in md and "server died" in md and "re-run" in md.lower()


def test_contested_calls_and_should_misses_are_listed_with_their_votes():
    d = base()
    d["decision"]["contested"] = [{"id": "q", "persona": "weak", "seed": 4, "run": "weak-s4", "severity": "must",
                                   "votes": ["fail", "pass", "pass"], "status": "pass", "reason": "r", "turns": [4]}]
    d["decision"]["should_misses"] = [{"id": "s", "persona": "weak", "seed": 4, "run": "weak-s4", "severity": "should",
                                       "status": "fail", "findings": [{"n": 6, "excerpt": "x"}], "turns": [], "reason": ""}]
    md = R.render_markdown(d)
    assert "Contested" in md and "fail, pass, pass" in md and "Should" in md


def test_the_json_carries_the_same_decision_and_per_run_expectation_rows_without_transcripts_inline():
    d = base()
    j = R.to_json(d)
    assert j["verdict"] == "NOT READY" and j["failures"][0]["id"] == "no_bare_okay"
    assert "transcript" not in j["runs"][0] and j["runs"][0]["transcript_file"].endswith("transcript.json")
    json.dumps(j)
