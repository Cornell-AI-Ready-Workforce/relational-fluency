"""A scratch copy of the sim repo with one scenario file taken from an older commit.
The real repo is only read."""
import os
import subprocess
from pathlib import Path

import pytest

from harness import scratch as S


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args], check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "scenarios" / "v3").mkdir(parents=True)
    (r / "server").mkdir()
    (r / "infra" / "terraform" / ".terraform").mkdir(parents=True)
    (r / "infra" / "terraform" / "ecs.tf").write_text("env", encoding="utf-8")
    (r / "infra" / "terraform" / ".terraform" / "big.bin").write_text("x" * 1000, encoding="utf-8")
    (r / "data").mkdir()
    (r / "data" / "study.json").write_text("participant", encoding="utf-8")
    (r / ".venv" / "bin").mkdir(parents=True)
    (r / ".env").write_text("SECRET=1", encoding="utf-8")
    (r / "server" / "app.py").write_text("app", encoding="utf-8")
    (r / "scenarios" / "v3" / "CS3_x.yaml").write_text("old: true\n", encoding="utf-8")
    git(r, "init", "-q")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "old")
    (r / "scenarios" / "v3" / "CS3_x.yaml").write_text("new: true\n", encoding="utf-8")
    return r


def old_rev(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def test_the_copy_has_the_code_and_the_old_scenario_and_leaves_the_real_one_alone(repo, tmp_path):
    dest = tmp_path / "scratch"
    rev = old_rev(repo)
    S.make_scratch(repo, dest, rev=rev, file="scenarios/v3/CS3_x.yaml")
    assert (dest / "server" / "app.py").read_text(encoding="utf-8") == "app"
    assert (dest / "scenarios" / "v3" / "CS3_x.yaml").read_text(encoding="utf-8") == "old: true\n"
    assert (repo / "scenarios" / "v3" / "CS3_x.yaml").read_text(encoding="utf-8") == "new: true\n"


def test_study_data_git_history_terraform_providers_and_the_env_file_are_not_copied(repo, tmp_path):
    dest = tmp_path / "scratch"
    S.make_scratch(repo, dest)
    assert not (dest / "data").exists() and not (dest / ".git").exists()
    assert not (dest / "infra" / "terraform" / ".terraform").exists()
    assert (dest / "infra" / "terraform" / "ecs.tf").exists()


def test_the_venv_and_env_are_symlinks_to_the_real_ones_not_copies(repo, tmp_path):
    dest = tmp_path / "scratch"
    S.make_scratch(repo, dest)
    assert (dest / ".venv").is_symlink() and os.readlink(dest / ".venv") == str(repo / ".venv")
    assert (dest / ".env").is_symlink() and os.readlink(dest / ".env") == str(repo / ".env")


def test_a_destination_inside_the_repo_is_refused_and_so_is_an_existing_one(repo, tmp_path):
    with pytest.raises(SystemExit):
        S.make_scratch(repo, repo / "scratch")
    d = tmp_path / "there"
    d.mkdir()
    with pytest.raises(SystemExit):
        S.make_scratch(repo, d)


def test_an_unknown_rev_or_file_fails_before_anything_is_copied(repo, tmp_path):
    dest = tmp_path / "scratch"
    with pytest.raises(SystemExit):
        S.make_scratch(repo, dest, rev="deadbeef", file="scenarios/v3/CS3_x.yaml")
    assert not dest.exists()
    with pytest.raises(SystemExit):
        S.make_scratch(repo, dest, rev=old_rev(repo), file="scenarios/v3/NOPE.yaml")
    assert not dest.exists()
