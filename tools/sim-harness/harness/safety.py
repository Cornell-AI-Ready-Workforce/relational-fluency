"""Checks that nothing a harness run does can reach the study bucket (plan 3.3).

Guard-rail module: find_aws_references skips this file and env.py, which have
to name what they forbid.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

_AWS_PATTERNS = re.compile(
    r"boto3|botocore|s3://|amazonaws|\bs3api\b|\"aws\"|'aws'|aws\s+s3|aws\s+sts",
    re.IGNORECASE)
_GUARD_FILES = {"safety.py", "env.py"}


def find_aws_references(root: Path) -> List[Tuple[Path, int, str]]:
    """[(file, line number, line)] for every .py file under `root` that mentions
    an AWS SDK, an s3:// URL or the AWS CLI, except the two guard modules."""
    hits = []
    for path in sorted(Path(root).rglob("*.py")):
        if path.name in _GUARD_FILES:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _AWS_PATTERNS.search(line):
                hits.append((path, n, line.strip()))
    return hits


def verify_health(health: Mapping, *, key_expected: bool) -> List[str]:
    """Violations in a /health answer: storage must be unreachable, and the
    harness's own server key must be the one in force."""
    out = []
    storage = health.get("storage") or {}
    for field in ("ok", "readable", "writable"):
        if storage.get(field):
            out.append(f"/health storage.{field} is true: this server can reach the study bucket")
    if key_expected and not health.get("session_key_configured"):
        out.append("/health session_key_configured is false: the harness key is not in force")
    return out


def verify_run_dir(run_dir: Path, *, key: str) -> List[str]:
    """Violations in a finished run folder: an archive that uploaded something,
    a log that names S3, or a log that contains the server key."""
    run_dir = Path(run_dir)
    out = []
    for arch in sorted((run_dir / "data").rglob("archive.json")):
        try:
            rec = json.loads(arch.read_text(encoding="utf-8"))
        except ValueError:
            out.append(f"archive record unreadable: {arch.relative_to(run_dir)}")
            continue
        if rec.get("ok") or rec.get("uploaded"):
            out.append(f"archive uploaded something: {arch.relative_to(run_dir)}")
    log = run_dir / "server.log"
    text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
    if re.search(r"amazonaws|\bs3[.:/-]", text, re.IGNORECASE):
        out.append("server log mentions S3")
    if key and key in text:
        out.append("server log contains the server key")
    return out


def snapshot_tree(root: Path, ignore: Iterable[str] = ()) -> Dict[str, Tuple[int, int]]:
    """{relative path: (size, mtime_ns)} for every file under root."""
    root, ignore = Path(root), set(ignore)
    snap = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if path.is_file() and not (set(rel.parts) & ignore):
            st = path.stat()
            snap[str(rel)] = (st.st_size, st.st_mtime_ns)
    return snap


def diff_snapshots(before: Mapping, after: Mapping) -> Dict[str, List[str]]:
    return {
        "added": sorted(set(after) - set(before)),
        "removed": sorted(set(before) - set(after)),
        "changed": sorted(k for k in set(before) & set(after) if before[k] != after[k]),
    }


def git_porcelain(repo: Path) -> Optional[str]:
    """`git status --porcelain` of the checkout, read-only; None if git fails.
    Compared before and after a run: a harness run must not change the repo."""
    try:
        r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "-uall"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None
