"""Planning a run set, building each run's command, and reading results back."""
import json
from pathlib import Path

import pytest
import yaml

from harness import live_run as L
from harness import runset as RS

ROOT = Path(__file__).resolve().parents[1]
SPEC = yaml.safe_load((ROOT / "specs" / "CS3.yaml").read_text(encoding="utf-8"))
ORDER = ["strong", "weak", "vague", "adversarial", "off_topic", "are_you_real"]


def test_quick_is_every_persona_once_with_the_base_seed():
    plan = RS.plan_runs(SPEC, "quick", base_seed=10)
    assert [(p["persona"], p["seed"]) for p in plan] == [(x, 10) for x in ORDER]


def test_full_is_three_of_strong_and_weak_and_two_of_the_rest_with_consecutive_seeds():
    plan = RS.plan_runs(SPEC, "full", base_seed=1)
    count = {}
    for p in plan:
        count.setdefault(p["persona"], []).append(p["seed"])
    assert count["strong"] == [1, 2, 3] and count["weak"] == [1, 2, 3]
    assert all(count[x] == [1, 2] for x in ("vague", "adversarial", "off_topic", "are_you_real"))
    assert len(plan) == 3 + 3 + 2 * 4


def test_a_persona_filter_keeps_order_and_rejects_unknown_ones():
    assert [p["persona"] for p in RS.plan_runs(SPEC, "quick", personas=["weak", "strong"])] == ["strong", "weak"]
    with pytest.raises(SystemExit):
        RS.plan_runs(SPEC, "quick", personas=["nobody"])


def test_quick_and_full_together_is_an_error():
    with pytest.raises(SystemExit):
        RS.resolve_mode(quick=True, full=True)
    assert RS.resolve_mode(quick=False, full=False) == "quick"
    assert RS.resolve_mode(quick=False, full=True) == "full"


def test_batches_are_at_most_three_and_ports_are_distinct_and_never_8765():
    plan = RS.plan_runs(SPEC, "quick")
    batches = RS.batches(plan, workers=3)
    assert [len(b) for b in batches] == [3, 3]
    ports = RS.assign_ports(3)
    assert len(set(ports)) == 3 and 8765 not in ports


def test_the_run_command_has_the_set_folder_port_and_no_meter_and_the_real_repo_for_the_bridge(tmp_path):
    cmd = RS.run_command(py="/x/python", scenario="CS3", persona="weak", seed=2, port=8802, set_dir=tmp_path,
                         repo=Path("/scratch/repo"), bridge_repo=Path("/real/repo"), max_wall=None)
    assert cmd[:3] == ["/x/python", "-m", "harness.live_run"]
    for pair in (["--persona", "weak"], ["--seed", "2"], ["--port", "8802"], ["--repo", "/scratch/repo"],
                 ["--bridge-repo", "/real/repo"], ["--runs-dir", str(tmp_path)], ["--run-name", "weak-s2"]):
        i = cmd.index(pair[0])
        assert cmd[i + 1] == pair[1], pair
    assert "--skip-meter" in cmd and "--max-wall" not in cmd


def test_live_run_accepts_the_runner_flags():
    ns = L.build_parser().parse_args(["CS3", "--persona", "weak", "--runs-dir", "/tmp/x", "--run-name", "weak-s1",
                                      "--skip-meter", "--bridge-repo", "/r"])
    assert ns.runs_dir == Path("/tmp/x") and ns.run_name == "weak-s1" and ns.skip_meter and ns.bridge_repo == Path("/r")


def test_the_time_estimate_counts_batches_not_runs():
    plan = RS.plan_runs(SPEC, "quick")
    est = RS.estimate(plan, workers=3)
    assert est["runs"] == 6 and est["batches"] == 2 and est["minutes"] == 2 * RS.MINUTES_PER_BATCH
    assert est["persona_calls_approx"] > 0


def _write_run(d, *, passed=True, character_turns=5, safety=(), cleanup=(), session=True):
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"passed": passed, "problems": [] if passed else ["server died"],
        "character_turns": character_turns, "safety_violations": list(safety), "cleanup_problems": list(cleanup),
        "session_id": "s_1" if session else None, "beats_fired": ["t1"], "latency_s": {"p50": 2.0, "p90": 2.4},
        "probe_turns_skipped_in_latency": 1, "persona_model": "m", "ended_by": "persona", "completed": True}), encoding="utf-8")
    (d / "transcript.json").write_text(json.dumps([{"n": 1, "speaker": "learner", "text": "hi", "probe": False}]), encoding="utf-8")


def test_a_complete_run_is_ok(tmp_path):
    _write_run(tmp_path / "r")
    r = RS.load_run(tmp_path / "r", persona="weak", seed=1)
    assert r["ok"] is True and r["run"] == "r" and r["beats_fired"] == ["t1"] and r["transcript"][0]["text"] == "hi"


def test_a_run_with_no_character_turn_or_a_failed_plumbing_check_is_not_ok(tmp_path):
    _write_run(tmp_path / "a", character_turns=0)
    _write_run(tmp_path / "b", passed=False)
    assert RS.load_run(tmp_path / "a", persona="weak", seed=1)["ok"] is False
    b = RS.load_run(tmp_path / "b", persona="weak", seed=1)
    assert b["ok"] is False and "server died" in b["problems"]


def test_a_run_whose_runner_crashed_has_no_run_json_and_says_so(tmp_path):
    (tmp_path / "c").mkdir()
    r = RS.load_run(tmp_path / "c", persona="weak", seed=1, exit_code=1)
    assert r["ok"] is False and "no run.json" in r["problems"][0] and "exit code 1" in r["problems"][0]


def test_safety_and_cleanup_problems_across_runs_are_collected_with_their_run(tmp_path):
    _write_run(tmp_path / "a", safety=["data/ changed"])
    _write_run(tmp_path / "b", cleanup=["port 8802 still bound"])
    runs = [RS.load_run(tmp_path / "a", persona="weak", seed=1), RS.load_run(tmp_path / "b", persona="strong", seed=1)]
    assert RS.safety_problems(runs) == ["a: data/ changed", "b: port 8802 still bound"]
