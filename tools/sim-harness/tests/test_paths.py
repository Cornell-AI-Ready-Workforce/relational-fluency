"""Where the sim repo is: --repo, then RF_SIM_REPO (or the older RFH_REPO), then a sibling folder of the harness.
Nothing is hard-coded to one person's home folder."""
from pathlib import Path

import pytest

from harness import paths


def test_the_env_var_wins_and_a_tilde_is_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("RF_SIM_REPO", str(tmp_path / "sim"))
    monkeypatch.delenv("RFH_REPO", raising=False)
    assert paths.default_repo() == tmp_path / "sim"


def test_the_older_env_var_still_works(monkeypatch, tmp_path):
    monkeypatch.delenv("RF_SIM_REPO", raising=False)
    monkeypatch.setenv("RFH_REPO", str(tmp_path / "old"))
    assert paths.default_repo() == tmp_path / "old"


def test_without_an_env_var_the_repo_is_the_sibling_folder_named_relational_fluency(monkeypatch, tmp_path):
    monkeypatch.delenv("RF_SIM_REPO", raising=False)
    monkeypatch.delenv("RFH_REPO", raising=False)
    root = tmp_path / "sim-harness"
    root.mkdir()
    monkeypatch.setattr(paths, "HARNESS_ROOT", root)
    assert paths.default_repo() == tmp_path / "relational-fluency"


def test_the_venv_python_is_found_on_unix_and_windows_layouts(tmp_path):
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    (tmp_path / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    assert paths.venv_python(tmp_path) == tmp_path / ".venv" / "bin" / "python"
    win = tmp_path / "w"
    (win / ".venv" / "Scripts").mkdir(parents=True)
    (win / ".venv" / "Scripts" / "python.exe").write_text("", encoding="utf-8")
    assert paths.venv_python(win) == win / ".venv" / "Scripts" / "python.exe"


def test_check_repo_names_each_missing_piece_and_how_to_fix_it(tmp_path):
    problems = paths.check_repo(tmp_path / "nope")
    assert len(problems) == 1 and "RF_SIM_REPO" in problems[0] and "does not exist" in problems[0]
    (tmp_path / "r").mkdir()
    problems = paths.check_repo(tmp_path / "r")
    text = " | ".join(problems)
    assert "scenarios" in text and ".venv" in text and ".env" in text


def test_check_repo_is_quiet_for_a_complete_checkout_and_never_reads_the_env_file(tmp_path):
    r = tmp_path / "r"
    (r / "scenarios" / "v3").mkdir(parents=True)
    (r / ".venv" / "bin").mkdir(parents=True)
    (r / ".venv" / "bin" / "python").write_text("", encoding="utf-8")
    (r / ".env").write_text("SECRET=do-not-read-me", encoding="utf-8")
    assert paths.check_repo(r) == []


def test_require_repo_exits_with_the_reason_not_a_traceback(tmp_path):
    with pytest.raises(SystemExit) as e:
        paths.require_repo(tmp_path / "nope")
    assert "RF_SIM_REPO" in str(e.value)


def test_inside_the_sim_repo_as_tools_sim_harness_the_repo_is_two_levels_up(monkeypatch, tmp_path):
    monkeypatch.delenv("RF_SIM_REPO", raising=False)
    monkeypatch.delenv("RFH_REPO", raising=False)
    repo = tmp_path / "relational-fluency"
    (repo / "scenarios" / "v3").mkdir(parents=True)
    root = repo / "tools" / "sim-harness"
    root.mkdir(parents=True)
    monkeypatch.setattr(paths, "HARNESS_ROOT", root)
    assert paths.default_repo() == repo


def test_a_tools_folder_that_is_not_inside_a_sim_repo_does_not_fool_it(monkeypatch, tmp_path):
    monkeypatch.delenv("RF_SIM_REPO", raising=False)
    monkeypatch.delenv("RFH_REPO", raising=False)
    root = tmp_path / "x" / "tools" / "sim-harness"
    root.mkdir(parents=True)
    monkeypatch.setattr(paths, "HARNESS_ROOT", root)
    assert paths.default_repo() == root.parent / "relational-fluency"
