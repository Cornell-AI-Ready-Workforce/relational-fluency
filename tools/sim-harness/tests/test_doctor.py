"""`python -m harness.doctor`: what is missing on this machine, each with the fix."""
from pathlib import Path

from harness import doctor


def names(results):
    return {r["name"]: r for r in results}


def fake_repo(tmp_path):
    r = tmp_path / "sim"
    (r / "scenarios" / "v3").mkdir(parents=True, exist_ok=True)
    (r / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    (r / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (r / ".env").write_text("NEVER=read", encoding="utf-8")
    return r


def run(tmp_path, **kw):
    args = dict(repo=fake_repo(tmp_path), version=(3, 12), find=lambda m: object(), platform="darwin",
                which=lambda n: f"/usr/bin/{n}", port_free=lambda p: True)
    args.update(kw)
    return doctor.check_all(**args)


def test_everything_present_is_all_ok(tmp_path):
    res = run(tmp_path)
    assert all(r["ok"] for r in res) and doctor.exit_code(res) == 0


def test_an_old_python_is_a_problem_with_the_fix(tmp_path):
    r = names(run(tmp_path, version=(3, 8)))["python"]
    assert not r["ok"] and "3.10" in r["fix"]


def test_a_missing_package_is_named_with_the_pip_command(tmp_path):
    r = names(run(tmp_path, find=lambda m: None if m == "websockets" else object()))["packages"]
    assert not r["ok"] and "websockets" in r["detail"] and "pip install -r requirements.txt" in r["fix"]


def test_no_speech_engine_is_a_problem_that_says_what_to_install(tmp_path):
    r = names(run(tmp_path, platform="linux", which=lambda n: None))["speech"]
    assert not r["ok"] and "espeak-ng" in r["fix"]


def test_a_missing_sim_repo_names_the_variable_to_set(tmp_path):
    r = names(run(tmp_path, repo=tmp_path / "nope"))["sim repo"]
    assert not r["ok"] and "RF_SIM_REPO" in r["detail"] + r["fix"]


def test_the_manual_port_and_the_run_ports_are_checked_but_a_busy_manual_port_is_only_a_note(tmp_path):
    res = names(run(tmp_path, port_free=lambda p: p != 8801))
    assert not res["ports"]["ok"]
    res = names(run(tmp_path, port_free=lambda p: p != 8765))
    assert res["ports"]["ok"]


def test_the_report_prints_one_line_per_check_and_the_fix_under_a_failure(tmp_path):
    text = doctor.render(run(tmp_path, version=(3, 8)))
    assert "FAIL python" in text and "fix:" in text and "ok   packages" in text
    assert doctor.exit_code(run(tmp_path, version=(3, 8))) == 1
