"""Nothing here may depend on one person's machine: no home-folder paths in tracked files, one setup script, the
scripts in bin/ find their own interpreter, and the port range can be moved."""
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from harness import paths, runset

ROOT = Path(__file__).resolve().parents[1]


# Built from pieces so that this file does not match itself once it is committed.
PATTERN = re.compile("|".join([r"/Users/(?!x\b)\w+", r"/home/(?!x\b)\w+", "sneha" + "sish", "cornell" + "-aiw"]))


def tracked():
    r = subprocess.run(["git", "-C", str(ROOT), "ls-files"], capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    return [ROOT / f for f in r.stdout.splitlines() if (ROOT / f).is_file()]


def test_no_tracked_text_file_names_a_person_or_a_home_folder():
    bad = []
    for f in tracked():
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for m in PATTERN.finditer(text):
            bad.append(f"{f.relative_to(ROOT)}: {m.group(0)}")
    assert not bad, bad


def test_requirements_list_the_three_third_party_packages_the_harness_imports():
    text = (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    for pkg in ("pyyaml", "websockets", "pytest"):
        assert pkg in text


def test_there_is_one_setup_script_and_it_is_executable_and_does_the_four_things():
    f = ROOT / "setup.sh"
    assert f.exists() and f.stat().st_mode & stat.S_IXUSR
    text = f.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh") or text.startswith("#!/usr/bin/env bash")
    for needle in ("requirements.txt", "harness.doctor", "harness.install_command", ".venv"):
        assert needle in text, needle
    assert len(list(ROOT.glob("setup*"))) == 1


@pytest.mark.parametrize("name", ["test-scenario", "live-run", "canned-run", "sync-vendor"])
def test_each_bin_script_finds_its_own_folder_and_an_interpreter_without_a_fixed_path(name):
    text = (ROOT / "bin" / name).read_text(encoding="utf-8")
    assert 'dirname "$0"' in text and "RFH_PYTHON" in text and "python3" in text
    assert "/Users" not in text


def test_the_port_base_variable_moves_where_the_runs_look_for_free_ports(monkeypatch):
    monkeypatch.setenv("RFH_PORT_BASE", "8850")
    got = runset.assign_ports(3)
    assert got[0] >= 8850 and got == sorted(got)
    monkeypatch.delenv("RFH_PORT_BASE")
    assert runset.assign_ports(1)[0] >= 8801


def test_the_manual_port_is_never_handed_out_even_if_the_base_is_set_there(monkeypatch):
    monkeypatch.setenv("RFH_PORT_BASE", "8765")
    assert 8765 not in runset.assign_ports(2)
