"""Where things are, without assuming whose machine this is.

The sim repo (relational-fluency) is found from, in order: a --repo argument, the RF_SIM_REPO environment
variable (RFH_REPO still works), then the repo this folder lives in (as tools/sim-harness), then a folder named relational-fluency next to this one."""
from __future__ import annotations

import os
from pathlib import Path
from typing import List

HARNESS_ROOT = Path(__file__).resolve().parents[1]
FIX = "Set RF_SIM_REPO to your relational-fluency checkout (or pass --repo)."
ENV_FILE = ".env"


def default_repo() -> Path:
    env = os.environ.get("RF_SIM_REPO") or os.environ.get("RFH_REPO")
    if env:
        return Path(env).expanduser()
    # Living inside the sim repo itself, as <repo>/tools/sim-harness.
    inside = HARNESS_ROOT.parents[1] if len(HARNESS_ROOT.parents) > 1 else None
    if inside is not None and HARNESS_ROOT.parent.name == "tools" and (inside / "scenarios" / "v3").is_dir():
        return inside
    return HARNESS_ROOT.parent / "relational-fluency"


def venv_python(repo: Path) -> Path:
    """The repo's own interpreter: .venv/bin/python on macOS and Linux, .venv/Scripts/python.exe on Windows."""
    unix = Path(repo) / ".venv" / "bin" / "python"
    win = Path(repo) / ".venv" / "Scripts" / "python.exe"
    return win if win.exists() and not unix.exists() else unix


def check_repo(repo: Path) -> List[str]:
    """What is missing from the sim checkout, each with the fix. Looks at whether files exist; it never opens the
    environment file."""
    repo = Path(repo)
    if not repo.is_dir():
        return [f"the sim repo {repo} does not exist. {FIX}"]
    out = []
    if not (repo / "scenarios" / "v3").is_dir():
        out.append(f"{repo} has no scenarios/v3 folder: it is not a relational-fluency checkout. {FIX}")
    if not venv_python(repo).exists():
        out.append(f"{repo} has no .venv: create it there (python -m venv .venv, then pip install -r requirements.txt); "
                   "the harness uses that interpreter for the gateway and the server")
    if not (repo / ENV_FILE).exists():
        out.append(f"{repo} has no {ENV_FILE} file: the gateway key lives there (see its example file); "
                   "the harness never reads it itself")
    return out


def require_repo(repo: Path) -> None:
    problems = check_repo(repo)
    if problems:
        raise SystemExit("\n".join(problems))
