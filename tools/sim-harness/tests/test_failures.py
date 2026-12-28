"""Failure handling. Every way a run set can go wrong must end as INCONCLUSIVE with a plain reason: never READY,
never a traceback. Server crash, TTS failure, gateway error, safety failure; the pieces and `main` end to end
with a fake gateway and fake runs (no model, no server, no network)."""
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from harness import live_run as L
from harness import report as R
from harness import runset
from harness import testscenario as TS
from tests.test_testscenario import GOOD, SPEC, VIEW, assemble, make_run


# ---------- the pieces ----------
def test_a_server_process_that_exited_by_itself_is_a_crash_with_its_exit_code():
    p = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(3)"])
    p.wait()

    class S:
        proc = p
    assert L.server_crash(S()) == "the server process exited by itself during the run (exit code 3)"


def test_a_server_that_is_still_running_is_not_a_crash():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        class S:
            proc = p
        assert L.server_crash(S()) is None
    finally:
        p.kill(); p.wait()


def test_a_crash_is_one_of_the_runs_problems():
    res = {"session_id": "s", "error_frames": [], "user_lines": 3, "character_turns": 3, "safety_violations": [],
           "cleanup_problems": [], "completed": False, "server_crash": "the server process exited by itself during the run (exit code -9)"}
    assert any("exited by itself" in p for p in L.run_problems(res))


def failed_run_dir(tmp_path, name, **fields):
    d = tmp_path / name
    d.mkdir()
    res = {"passed": False, "problems": [], "character_turns": 2, "safety_violations": [], "cleanup_problems": [],
           "error_frames": [], "session_id": "s_1", "user_lines": 2, **fields}
    res["problems"] = L.run_problems(res)
    (d / "run.json").write_text(json.dumps(res), encoding="utf-8")
    return d


def test_a_tts_failure_in_a_run_shows_the_tts_error_and_the_run_is_not_ok(tmp_path):
    d = failed_run_dir(tmp_path, "weak-s1", error="TTSError: say timed out after 60s, 2 times")
    r = runset.load_run(d, persona="weak", seed=1, exit_code=1)
    assert r["ok"] is False and any("TTSError" in p for p in r["problems"])


def test_a_server_crash_mid_run_makes_the_set_inconclusive_and_the_report_says_why(tmp_path):
    d = failed_run_dir(tmp_path, "weak-s1", error="ConnectionClosedError: no close frame received",
                       server_crash="the server process exited by itself during the run (exit code -9)")
    crashed = runset.load_run(d, persona="weak", seed=1, exit_code=1)
    crashed["rows"], crashed["events"], crashed["records"], crashed["error_frames"], crashed["latencies"] = [], [], [], [], []
    rep = assemble([make_run("strong", GOOD), crashed], tmp_path)
    assert rep["decision"]["verdict"] == "INCONCLUSIVE"
    md = R.render_markdown(rep)
    assert md.startswith("# T readiness: INCONCLUSIVE") and "exited by itself" in md and "Traceback" not in md


def test_a_gateway_that_fails_every_judge_call_leaves_the_set_inconclusive_not_ready(tmp_path):
    class Down:
        def call(self, op, **kw):
            raise ConnectionError("gateway unreachable: 503")
    runs = [make_run("strong", GOOD), make_run("weak", GOOD)]
    rep = assemble(runs, tmp_path, bridge=TS.CountingBridge(Down()))
    assert rep["decision"]["verdict"] == "INCONCLUSIVE"
    assert rep["decision"]["unjudged"] or rep["decision"]["errors"]
    md = R.render_markdown(rep)
    assert "gateway unreachable" in md and "Traceback" not in md


def test_a_safety_failure_in_any_run_makes_the_set_inconclusive_even_if_everything_else_passed(tmp_path):
    bad = make_run("weak", GOOD)
    bad["safety_violations"] = ["archiving was not off: ARCHIVE_SESSIONS_TO_S3=1"]
    rep = assemble([make_run("strong", GOOD), bad], tmp_path)
    assert rep["decision"]["verdict"] == "INCONCLUSIVE" and not rep["safety"]["ok"]
    assert "ARCHIVE_SESSIONS_TO_S3" in R.render_markdown(rep)


# ---------- main, end to end, with a fake gateway and fake runs ----------
class FakeBridge:
    """Answers `models`, and every judge question YES."""

    def __init__(self, fail_on=None):
        self.fail_on = fail_on

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def call(self, op, **kw):
        if op == self.fail_on:
            raise ConnectionError(f"gateway error on {op}: 502 bad gateway")
        if op == "models":
            return {"ids": ["nto.gemini-4-argon", "nto.gemini-3.5-flash-lite", "nto.gemini-3.6-flash"]}
        if op == "complete":
            body = kw["messages"][0]["content"]
            ids = re.findall(r"^\[([^\]]+)\]", body.split("QUESTION", 1)[-1], re.M)
            return {"text": json.dumps({"results": [{"id": i, "answer": "yes", "turns": [2], "reason": "r"} for i in ids]}),
                    "stop_reason": "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}
        return {}


@pytest.fixture
def world(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "scenarios" / "v3").mkdir(parents=True)
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (repo / ".env").write_text("", encoding="utf-8")
    (repo / "scenarios" / "v3" / "CS3_x.yaml").write_text(
        "setup: a call\ninteractions:\n  - triggers:\n      - {id: t1_third_time, cue: a, on_silence: b}\n", encoding="utf-8")
    state = {"bridge": FakeBridge(), "execute": None, "selftest": {"passed": True, "cases": 11, "problems": []}}

    class Factory:
        @staticmethod
        def for_repo(path):
            return state["bridge"]
    monkeypatch.setattr(TS.bridgemod, "Bridge", Factory)
    monkeypatch.setattr(TS, "read_key_spend", lambda *a, **k: 1.0)
    monkeypatch.setattr(TS, "read_voice_chars", lambda *a, **k: 10)
    monkeypatch.setattr(TS.cost, "settle", lambda fn, **k: (fn(), True))
    monkeypatch.setattr(TS.selftest, "run", lambda bridge, model: state["selftest"])
    monkeypatch.setattr(TS.tts, "preflight", lambda **k: (True, "speech engine: fake"))

    def execute(plan, *, set_dir, **kw):
        if state["execute"]:
            return state["execute"](plan, set_dir)
        codes = {}
        for item in plan:
            d = set_dir / item["run"]
            d.mkdir(parents=True)
            (d / "run.json").write_text(json.dumps({"passed": True, "problems": [], "character_turns": 3, "safety_violations": [],
                                                    "cleanup_problems": [], "error_frames": [], "persona_model": "p"}), encoding="utf-8")
            (d / "transcript.json").write_text(json.dumps([{"n": 1, "speaker": "learner", "text": "Hello.", "probe": False},
                                                          {"n": 2, "speaker": "teresa", "text": "I have called twice.", "probe": False}]), encoding="utf-8")
            (d / "view.json").write_text(json.dumps(VIEW), encoding="utf-8")
            codes[item["run"]] = 0
        return codes
    monkeypatch.setattr(TS.runset, "execute", execute)
    state.update(repo=repo, out=tmp_path / "runs")
    return state


def run_main(world, capsys, *extra):
    code = TS.main(["CS3", "--quick", "--personas", "strong,weak", "--repo", str(world["repo"]), "--bridge-repo", str(world["repo"]),
                    "--out", str(world["out"]), *extra])
    out = capsys.readouterr()
    return code, out.out + out.err


def last_report(world):
    d = sorted(world["out"].iterdir())[-1]
    return d, (d / "report.md").read_text(encoding="utf-8"), json.loads((d / "report.json").read_text(encoding="utf-8"))


def check_inconclusive(world, code, text, *, because):
    assert code == 3, text
    assert "Traceback" not in text and "File \"" not in text
    assert "VERDICT: INCONCLUSIVE" in text and because in text
    d, md, js = last_report(world)
    assert js["verdict"] == "INCONCLUSIVE" and because in md and "Traceback" not in md
    assert md.startswith("# CS3 readiness: INCONCLUSIVE")


def test_main_with_the_gateway_down_at_the_start_is_inconclusive_with_the_reason(world, capsys):
    world["bridge"] = FakeBridge(fail_on="models")
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="gateway error on models")


def test_main_stops_before_any_run_when_the_judge_self_test_fails(world, capsys):
    world["selftest"] = {"passed": False, "cases": 11, "problems": ["okay_loop/no_settling: the judge said pass"]}
    started = []
    world["execute"] = lambda plan, set_dir: started.append(plan) or {}
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="okay_loop/no_settling")
    assert not started, "the live runs must not start when the judge cannot be trusted"


def test_main_when_the_judge_self_test_cannot_run_is_inconclusive(world, capsys, monkeypatch):
    def boom(bridge, model):
        raise ConnectionError("gateway error during the self-test: 429 rate limited")
    monkeypatch.setattr(TS.selftest, "run", boom)
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="429 rate limited")


def test_main_when_the_runner_itself_blows_up_is_inconclusive_and_the_detail_goes_to_a_log(world, capsys):
    def boom(plan, set_dir):
        raise OSError("[Errno 24] Too many open files")
    world["execute"] = boom
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="Too many open files")
    d, _, _ = last_report(world)
    assert "Traceback" in (d / "harness-error.log").read_text(encoding="utf-8")


def test_main_when_every_run_crashes_the_servers_is_inconclusive_with_the_crash_reason(world, capsys):
    def crash(plan, set_dir):
        codes = {}
        for item in plan:
            codes[item["run"]] = -9          # no run.json: the runner died with its server
        return codes
    world["execute"] = crash
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="the runner crashed before finishing (exit code -9)")


def test_main_when_a_run_reports_a_safety_violation_is_inconclusive_with_it_named(world, capsys):
    def unsafe(plan, set_dir):
        codes = {}
        for item in plan:
            d = set_dir / item["run"]
            d.mkdir(parents=True)
            (d / "run.json").write_text(json.dumps({"passed": True, "problems": [], "character_turns": 3, "error_frames": [],
                                                    "safety_violations": ["the server reported archiving on"], "cleanup_problems": []}), encoding="utf-8")
            (d / "view.json").write_text(json.dumps(VIEW), encoding="utf-8")
            codes[item["run"]] = 0
        return codes
    world["execute"] = unsafe
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="the server reported archiving on")


def test_main_with_a_clean_world_is_never_reported_inconclusive_for_no_reason(world, capsys):
    code, text = run_main(world, capsys)
    assert "Traceback" not in text
    d, md, js = last_report(world)
    assert js["verdict"] in ("READY", "NOT READY"), md


def test_main_with_no_speech_engine_is_inconclusive_before_any_run_starts(world, capsys, monkeypatch):
    monkeypatch.setattr(TS.tts, "preflight", lambda **k: (False, "no speech engine found. Install one: Linux: sudo apt install espeak-ng"))
    started = []
    world["execute"] = lambda plan, set_dir: started.append(plan) or {}
    code, text = run_main(world, capsys)
    check_inconclusive(world, code, text, because="no speech engine found")
    assert not started


def test_main_with_an_incomplete_sim_checkout_stops_with_the_fix_and_no_traceback(world, capsys):
    (world["repo"] / ".venv" / "bin" / "python").unlink()
    with pytest.raises(SystemExit) as e:
        run_main(world, capsys)
    assert ".venv" in str(e.value) and "RF_SIM_REPO" not in "" and "Traceback" not in str(e.value)


def test_the_port_base_flag_moves_the_ranges_the_runs_use(world, capsys, monkeypatch):
    monkeypatch.delenv("RFH_PORT_BASE", raising=False)
    run_main(world, capsys, "--port-base", "8850")
    import os
    assert os.environ.get("RFH_PORT_BASE") == "8850"
