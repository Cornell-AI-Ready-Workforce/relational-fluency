"""`python -m harness.doctor`: what is missing on this machine, each with the fix.

Checks Python, the packages, a speech engine, the sim repo checkout (that its files exist; it never opens the
gateway key file), and that the ports the runs use are free. Exit code 0 when nothing required is missing."""
from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path
from typing import Callable, List

from . import paths, ports, tts

MIN_PYTHON = (3, 10)
PACKAGES = {"yaml": "pyyaml", "websockets": "websockets", "pytest": "pytest"}


def _r(name: str, ok: bool, detail: str, fix: str = "", required: bool = True) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "fix": fix, "required": required}


def check_all(*, repo: Path = None, version=None, find: Callable = importlib.util.find_spec, platform: str = None,
              which: Callable = shutil.which, port_free: Callable[[int], bool] = ports.is_free) -> List[dict]:
    version = version or sys.version_info[:2]
    repo = Path(repo) if repo is not None else paths.default_repo()
    out = []
    ok = tuple(version[:2]) >= MIN_PYTHON
    out.append(_r("python", ok, f"Python {version[0]}.{version[1]}",
                  "" if ok else f"install Python {MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer and re-run setup.sh"))
    missing = [pip for mod, pip in PACKAGES.items() if find(mod) is None]
    out.append(_r("packages", not missing, "all present" if not missing else "missing: " + ", ".join(missing),
                  "" if not missing else "run ./setup.sh, or: .venv/bin/python -m pip install -r requirements.txt"))
    engine_ok, engine_msg = tts.preflight(platform=platform, which=which)
    out.append(_r("speech", engine_ok, engine_msg if engine_ok else "none found", "" if engine_ok else tts.INSTALL_HINT))
    problems = paths.check_repo(repo)
    out.append(_r("sim repo", not problems, str(repo) if not problems else "; ".join(problems),
                  "" if not problems else paths.FIX))
    busy = [p for p in range(ports.FIRST_PORT, ports.FIRST_PORT + 3) if not port_free(p)]
    out.append(_r("ports", not busy, "8801-8803 free" if not busy else f"in use: {busy}",
                  "" if not busy else "stop whatever holds them, or set RFH_PORT_BASE to another range (e.g. 8820)"))
    if not port_free(ports.MANUAL_PORT):
        out[-1]["detail"] += f"; note: {ports.MANUAL_PORT} is in use (the harness never uses it)"
    return out


def render(results: List[dict]) -> str:
    lines = []
    for r in results:
        lines.append(f"{'ok  ' if r['ok'] else 'FAIL'} {r['name']}: {r['detail']}")
        if not r["ok"] and r["fix"]:
            lines.append(f"     fix: {r['fix']}")
    return "\n".join(lines)


def exit_code(results: List[dict]) -> int:
    return 1 if any(r["required"] and not r["ok"] for r in results) else 0


def main(argv=None) -> int:
    results = check_all()
    print(render(results))
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())
