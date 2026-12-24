"""Assembling a run set into a report: hashes, labels, counting the judge's usage, and
an end-to-end assembly from synthetic runs with a fake gateway."""
import json
import re
from pathlib import Path

import pytest

from harness import report as R
from harness import testscenario as TS


def test_sha256_of_a_file(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text("x", encoding="utf-8")
    assert TS.sha256_file(p) == "2d711642b726b04401627ca9fbac32f5c8530fb1903cc4db02258717921a4881"


def test_build_label_names_the_git_commit_and_dirty_state_or_the_given_label(tmp_path):
    assert TS.build_label(tmp_path, given="scratch copy, CS3 from 3964ffe") == "scratch copy, CS3 from 3964ffe"
    assert "not a git checkout" in TS.build_label(tmp_path, given=None)


def test_beat_ids_come_from_the_scenario_and_the_spec(tmp_path):
    sc = tmp_path / "CS3_x.yaml"
    sc.write_text("interactions:\n  - triggers:\n      - {id: t1, cue: a, on_silence: b}\n      - {id: t2, cue: a, on_silence: b}\n", encoding="utf-8")
    assert TS.beats_in_scenario(sc) == ["t1", "t2"]
    spec = {"global": [{"id": "g", "check": "beat_fired", "beat": "t1"}],
            "personas": {"weak": {"expect": [{"id": "x", "check": "beat_not_fired", "id_": "t2"}]}}}
    assert TS.beats_in_spec(spec) == ["t1", "t2"]


def test_the_counting_bridge_adds_up_the_judges_usage():
    class B:
        def call(self, op, **kw):
            return {"text": "x", "usage": {"input_tokens": 100, "output_tokens": 7}}
    c = TS.CountingBridge(B())
    c.call("complete", model="m"); c.call("complete", model="m"); c.call("models")
    assert c.usage == {"calls": 2, "input_tokens": 200, "output_tokens": 14}


# ---- end to end, with a fake gateway ----
SPEC = {
    "scenario": "T", "reviewed_scenario_sha256": None, "limits": {"max_turns": 24, "max_wall_s": 780},
    "card": [{"id": "who_am_i", "kind": "llm", "severity": "must", "ask": "What is the learner's job?"},
             {"id": "first_line", "kind": "det", "severity": "must", "check": "first_howto_has_quoted_example"}],
    "global": [{"id": "no_bare_okay", "kind": "det", "severity": "never", "check": "character_reply_not_in",
                "words": ["okay"], "whole_reply": True}],
    "personas": {p: {"expect": []} for p in ["strong", "weak", "vague", "adversarial", "off_topic", "are_you_real"]},
}
SPEC["personas"]["weak"]["expect"] = [{"id": "supervisor_request", "kind": "llm", "severity": "must",
                                       "ask": "Did Teresa ask for a supervisor?"}]
VIEW = {"title": "T", "role": "support specialist", "situation": "You take a call.", "goal": "On this call, help.",
        "parts": [], "assets": [], "first_line_example": "Hello.", "characters": []}


class Smart:
    """Answers every question YES (the passing answer for these specs)."""

    def __init__(self):
        self.calls = []

    def call(self, op, **kw):
        self.calls.append(kw)
        ids = re.findall(r"^\[([^\]]+)\]", kw["messages"][0]["content"].split("QUESTION", 1)[1], re.M)
        return {"text": json.dumps({"results": [{"id": i, "answer": "yes", "turns": [2], "reason": "r"} for i in ids]}),
                "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 2}}


def make_run(persona, texts, ok=True):
    tr = []
    for i, (who, t) in enumerate(texts, 1):
        tr.append({"n": i, "speaker": who, "text": t, "probe": False, "interrupted": False})
    return {"persona": persona, "seed": 1, "run": f"{persona}-s1", "ok": ok, "problems": [] if ok else ["x"],
            "transcript": tr, "beats_fired": ["t1"], "latency_s": {"p50": 2.0, "p90": 2.4}, "probe_turns": 0, "turns": len(tr),
            "safety_violations": [], "cleanup_problems": [], "events": [{"type": "user_turn"}, {"type": "assistant_turn"}],
            "records": [], "error_frames": [], "latencies": [2.0], "participant_tokens": {}}


def assemble(runs, tmp_path, **kw):
    scen = tmp_path / "T_x.yaml"
    scen.write_text("setup: a call", encoding="utf-8")
    spec_path = tmp_path / "T.yaml"
    spec_path.write_text("spec", encoding="utf-8")
    args = dict(spec=SPEC, spec_path=spec_path, scenario_path=scen, runs=runs, view=VIEW, bridge=TS.CountingBridge(Smart()),
                judge_model="m", judge_differs=True, persona_model="p", selftest={"passed": True, "cases": 9, "problems": []},
                label="working tree", mode="quick", set_name="T-quick-1", wall_s=100.0, cost_meter={})
    args.update(kw)
    return TS.assemble(**args)


GOOD = [("learner", "Hello."), ("teresa", "I have called twice already about this payment.")]


def test_a_clean_set_is_ready_and_its_report_renders(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", GOOD)], tmp_path)
    assert rep["decision"]["verdict"] == "READY"
    md = R.render_markdown(rep)
    assert md.startswith("# T readiness: READY") and "strong-s1" in md


def test_a_bare_okay_makes_it_not_ready_and_the_report_shows_persona_seed_and_excerpt(tmp_path):
    bad = [("learner", "We are on it."), ("teresa", "Okay."), ("learner", "Soon."), ("teresa", "Okay.")]
    rep = assemble([make_run("strong", GOOD), make_run("weak", bad)], tmp_path)
    assert rep["decision"]["verdict"] == "NOT READY"
    f = rep["decision"]["failures"][0]
    assert (f["id"], f["persona"], f["seed"]) == ("no_bare_okay", "weak", 1)
    md = R.render_markdown(rep)
    assert "weak, seed 1" in md and "Okay." in md and "turn 2" in md


def test_a_run_that_did_not_complete_makes_it_inconclusive(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", [], ok=False)], tmp_path)
    assert rep["decision"]["verdict"] == "INCONCLUSIVE" and rep["decision"]["failed_runs"][0]["persona"] == "weak"


def test_a_safety_problem_in_any_run_makes_it_inconclusive_and_is_shown(tmp_path):
    r = make_run("strong", GOOD)
    r["safety_violations"] = ["the repo's data/ folder changed"]
    rep = assemble([r, make_run("weak", GOOD)], tmp_path)
    assert rep["decision"]["verdict"] == "INCONCLUSIVE" and rep["safety"]["ok"] is False
    assert "data/ folder changed" in R.render_markdown(rep)


def test_a_failed_selftest_makes_it_inconclusive(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", GOOD)], tmp_path,
                   selftest={"passed": False, "cases": 9, "problems": ["okay_loop/no_settling: the judge said pass"]})
    assert rep["decision"]["verdict"] == "INCONCLUSIVE"
    assert "okay_loop/no_settling" in R.render_markdown(rep)


def test_the_judges_token_usage_is_in_the_cost_block(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", GOOD)], tmp_path)
    assert rep["cost"]["judge"]["calls"] >= 2 and rep["cost"]["judge"]["input_tokens"] >= 20


def test_the_scenario_and_spec_hashes_and_the_unreviewed_spec_note_are_in_the_report(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", GOOD)], tmp_path)
    assert len(rep["scenario_sha256"]) == 64 and len(rep["spec_sha256"]) == 64
    assert any("not tied to a scenario version" in n for n in rep["decision"]["notes"])


def _fake_run_dir(d, persona, character_turns=3):
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"passed": True, "problems": [], "character_turns": character_turns,
                                            "safety_violations": [], "cleanup_problems": [], "error_frames": ["e1"],
                                            "persona_model": "pm"}), encoding="utf-8")
    (d / "transcript.json").write_text(json.dumps([{"n": 1, "speaker": "learner", "text": "hi", "probe": False}]), encoding="utf-8")
    (d / "view.json").write_text(json.dumps(VIEW), encoding="utf-8")
    (d / "participant_lines.json").write_text(json.dumps({"lines": [{"n": 1, "text": "hi", "input_tokens": 50, "output_tokens": 5}]}), encoding="utf-8")


def test_collect_runs_loads_each_planned_run_with_its_inputs_and_the_card_view(tmp_path):
    _fake_run_dir(tmp_path / "strong-s1", "strong")
    plan = [{"persona": "strong", "seed": 1, "run": "strong-s1"}, {"persona": "weak", "seed": 1, "run": "weak-s1"}]
    runs, view = TS.collect_runs(plan, tmp_path, {"strong-s1": 0, "weak-s1": 1})
    assert [r["ok"] for r in runs] == [True, False] and view["title"] == "T"
    assert runs[0]["error_frames"] == ["e1"] and runs[0]["participant_tokens"]["input_tokens"] == 50
    assert "exit code 1" in runs[1]["problems"][0]


# ---- judge agreement ----
def row(id_, sev, votes, persona="weak", run="weak-s1"):
    return {"id": id_, "severity": sev, "persona": persona, "seed": 1, "run": run, "votes": votes, "status": "pass", "kind": "llm"}


def test_agreement_summary_counts_unanimous_and_lists_splits_for_must_and_never_only():
    rows = [row("a", "must", ["pass", "pass", "pass"]), row("b", "never", ["pass", "fail", "pass"]),
            row("c", "should", ["pass", "fail", "fail"]), {"id": "d", "severity": "must", "kind": "det", "status": "pass"}]
    s = TS.agreement_summary(rows)
    assert (s["questions"], s["unanimous"], s["reads"]) == (2, 1, 3)
    assert [x["id"] for x in s["split"]] == ["b"] and s["split"][0]["votes"] == ["pass", "fail", "pass"]


def test_the_assembled_report_carries_the_agreement_and_the_markdown_shows_it(tmp_path):
    rep = assemble([make_run("strong", GOOD), make_run("weak", GOOD)], tmp_path)
    assert rep["agreement"]["questions"] >= 1 and rep["agreement"]["unanimous"] == rep["agreement"]["questions"]
    assert "Judge agreement" in R.render_markdown(rep)
    assert "agreement" in R.to_json(rep)
