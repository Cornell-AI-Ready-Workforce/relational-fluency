"""A scratch copy of the sim repo for testing a scenario text that is not the working tree's.

    python -m harness.scratch --repo /path/to/relational-fluency --dest /tmp/x \\
        --rev 3964ffe --file scenarios/v3/CS3_payment_mismatch.yaml

The real repo is only read (git show, and a file copy). No study data, git history,
Terraform providers or .env are copied; .venv and .env are symlinked so the server in
the copy runs with the same python and keys, and the harness never opens either.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path
from typing import Optional

SKIP_DIRS = {".git", ".venv", "data", ".terraform", "node_modules", "__pycache__", ".pytest_cache", "tests",
             "reddit-analysis"}
SKIP_FILES = {".env"}


def _ignore(_dir, names):
    return [n for n in names if n in SKIP_DIRS or n in SKIP_FILES or n.startswith(".env")]


def _git_show(repo: Path, rev: str, file: str) -> bytes:
    r = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{file}"], capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"cannot read {file} at {rev} in {repo}: {r.stderr.decode()[:200].strip()}")
    return r.stdout


def make_scratch(repo: Path, dest: Path, *, rev: Optional[str] = None, file: Optional[str] = None) -> Path:
    repo, dest = Path(repo).resolve(), Path(dest).resolve()
    if dest == repo or repo in dest.parents:
        raise SystemExit("the scratch copy must be outside the repo")
    if dest.exists():
        raise SystemExit(f"{dest} already exists; pick a new folder")
    old = _git_show(repo, rev, file) if rev and file else None      # fail before copying anything
    shutil.copytree(repo, dest, ignore=_ignore, symlinks=True)
    for name in (".venv", ".env"):
        if (repo / name).exists():
            (dest / name).symlink_to(repo / name)
    if old is not None:
        (dest / file).write_bytes(old)
    return dest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--dest", type=Path, required=True)
    ap.add_argument("--rev")
    ap.add_argument("--file")
    a = ap.parse_args(argv)
    print(make_scratch(a.repo, a.dest, rev=a.rev, file=a.file))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
