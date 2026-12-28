"""Copy tools/sim/{driver,stim,sequences}.py from the sim repo into
vendor/rf_sim/tools/sim/ unchanged, and write NOTICE.md with where they came from
and their sha256. Read-only on the repo (it reads three files and runs `git log`
and `git diff`). `--check` compares the vendored copies with the repo's current
files and exits 1 on drift, without writing anything."""
from __future__ import annotations

import argparse
import datetime
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

from . import paths

FILES = ("driver.py", "stim.py", "sequences.py")
ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "rf_sim"
DEFAULT_REPO = paths.default_repo()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def check(repo: Path) -> list:
    drift = []
    for name in FILES:
        src, dst = repo / "tools" / "sim" / name, VENDOR / "tools" / "sim" / name
        if not dst.exists() or sha256(src) != sha256(dst):
            drift.append(name)
    return drift


def sync(repo: Path) -> None:
    (VENDOR / "tools" / "sim").mkdir(parents=True, exist_ok=True)
    head = _git(repo, "rev-parse", "--short", "HEAD")
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    rows = []
    for name in FILES:
        src = repo / "tools" / "sim" / name
        shutil.copyfile(src, VENDOR / "tools" / "sim" / name)
        last = _git(repo, "log", "-1", "--format=%h", "--", f"tools/sim/{name}")
        dirty = subprocess.run(["git", "-C", str(repo), "diff", "--quiet", "HEAD", "--",
                                f"tools/sim/{name}"]).returncode != 0
        rows.append((name, sha256(src), last or "?", "differs from HEAD" if dirty else "same as HEAD"))
    lines = [
        "# Vendored from the sim repo",
        "",
        "Byte-for-byte copies, unmodified. Source: `relational-fluency/tools/sim/` "
        f"(branch `{branch}`, git sha `{head}`).",
        f"Copied on {datetime.date.today().isoformat()}.",
        "",
        "| file | sha256 | last commit touching it | state |",
        "| --- | --- | --- | --- |",
    ]
    lines += [f"| `{n}` | `{h}` | {c} | {s} |" for n, h, c, s in rows]
    lines += ["", "Do not edit these files. `tests/test_vendor.py` fails if one changes.",
              "Refresh with `bin/sync-vendor`; see whether the repo has moved on with `bin/sync-vendor --check`.",
              "`tools/sim/stim.py` is vendored because `driver.py` imports it; the harness replaces its",
              "`load` and `text` hooks at run time (`harness/linebank.py`) rather than editing it.", ""]
    (VENDOR / "NOTICE.md").write_text("\n".join(lines), encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    if args.check:
        drift = check(args.repo)
        print("vendored copies match the repo" if not drift else f"drift: {', '.join(drift)}")
        return 1 if drift else 0
    sync(args.repo)
    print(f"vendored {', '.join(FILES)} from {args.repo}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
