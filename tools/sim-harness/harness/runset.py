"""Plan a run set, build each run's command, run them three at a time, read results back."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from . import ports

ORDER = ["strong", "weak", "vague", "adversarial", "off_topic", "are_you_real"]
FULL_REPEATS = {"strong": 3, "weak": 3}
FULL_DEFAULT = 2
MINUTES_PER_BATCH = 7          # the server holds End below its 300 s floor, so every run takes about 6 minutes
PERSONA_CALLS_PER_RUN = 12
WORKERS = 3
ROOT = Path(__file__).resolve().parents[1]


def resolve_mode(*, quick: bool, full: bool) -> str:
    if quick and full:
        raise SystemExit("--quick and --full cannot be used together")
    return "full" if full else "quick"


def plan_runs(spec: dict, mode: str, *, base_seed: int = 1, personas: Optional[List[str]] = None) -> List[dict]:
    # the built-in six in their usual order, then any a scenario spec adds, as written
    known = [p for p in ORDER if p in spec["personas"]] + [p for p in spec["personas"] if p not in ORDER]
    if personas:
        bad = [p for p in personas if p not in known]
        if bad:
            raise SystemExit(f"unknown persona(s) for this spec: {', '.join(bad)} (known: {', '.join(known)})")
        known = [p for p in known if p in personas]
    plan = []
    for p in known:
        reps = 1 if mode == "quick" else FULL_REPEATS.get(p, FULL_DEFAULT)
        for i in range(reps):
            plan.append({"persona": p, "seed": base_seed + i, "run": f"{p}-s{base_seed + i}"})
    return plan


def batches(plan: List[dict], *, workers: int = WORKERS) -> List[List[dict]]:
    return [plan[i:i + workers] for i in range(0, len(plan), workers)]


def assign_ports(n: int) -> List[int]:
    """Free ports from RFH_PORT_BASE (default 8801) upward, so two harness processes can be given different ranges."""
    return ports.pick_ports(n, start=int(os.environ.get("RFH_PORT_BASE") or ports.FIRST_PORT))


def estimate(plan: List[dict], *, workers: int = WORKERS) -> dict:
    b = math.ceil(len(plan) / workers) if plan else 0
    return {"runs": len(plan), "batches": b, "minutes": b * MINUTES_PER_BATCH,
            "persona_calls_approx": len(plan) * PERSONA_CALLS_PER_RUN}


def run_command(*, py: str, scenario: str, persona: str, seed: int, port: int, set_dir: Path, repo: Path,
                bridge_repo: Path, max_wall: Optional[float]) -> List[str]:
    cmd = [py, "-m", "harness.live_run", scenario, "--persona", persona, "--seed", str(seed), "--port", str(port),
           "--repo", str(repo), "--bridge-repo", str(bridge_repo), "--runs-dir", str(set_dir),
           "--run-name", f"{persona}-s{seed}", "--skip-meter"]
    if max_wall is not None:
        cmd += ["--max-wall", str(max_wall)]
    return cmd


def load_run(run_dir: Path, *, persona: str, seed: int, exit_code: Optional[int] = None) -> dict:
    run_dir = Path(run_dir)
    base = {"persona": persona, "seed": seed, "run": run_dir.name, "ok": False, "problems": [], "rows": [],
            "transcript": [], "beats_fired": [], "latency_s": {}, "probe_turns": 0, "turns": 0,
            "safety_violations": [], "cleanup_problems": []}
    rj = run_dir / "run.json"
    if not rj.exists():
        base["problems"] = [f"no run.json: the runner crashed before finishing (exit code {exit_code})"]
        return base
    res = json.loads(rj.read_text(encoding="utf-8"))
    tr = json.loads((run_dir / "transcript.json").read_text(encoding="utf-8")) if (run_dir / "transcript.json").exists() else []
    base.update(
        transcript=tr, beats_fired=res.get("beats_fired", []), latency_s=res.get("latency_s", {}),
        probe_turns=res.get("probe_turns_skipped_in_latency", 0), turns=len(tr),
        safety_violations=res.get("safety_violations", []), cleanup_problems=res.get("cleanup_problems", []),
        ended_by=res.get("ended_by"), completed=res.get("completed"), persona_model=res.get("persona_model"),
        problems=list(res.get("problems", [])))
    if not res.get("character_turns"):
        base["problems"].append("the character never replied")
    base["ok"] = bool(res.get("passed")) and bool(res.get("character_turns"))
    return base


def safety_problems(runs: List[dict]) -> List[str]:
    out = []
    for r in runs:
        out += [f"{r['run']}: {p}" for p in r.get("safety_violations", [])]
        out += [f"{r['run']}: {p}" for p in r.get("cleanup_problems", [])]
    return out


def execute(plan: List[dict], *, scenario: str, repo: Path, bridge_repo: Path, set_dir: Path,
            max_wall: Optional[float], workers: int = WORKERS, log=print) -> Dict[str, int]:
    """Run the plan, `workers` at a time, each on its own port. Returns {run: exit code}."""
    exit_codes: Dict[str, int] = {}
    set_dir.mkdir(parents=True, exist_ok=True)
    for batch in batches(plan, workers=workers):
        port_list = assign_ports(len(batch))
        procs = []
        for item, port in zip(batch, port_list):
            cmd = run_command(py=sys.executable, scenario=scenario, persona=item["persona"], seed=item["seed"],
                              port=port, set_dir=set_dir, repo=repo, bridge_repo=bridge_repo, max_wall=max_wall)
            logf = open(set_dir / f"{item['run']}.runner.log", "wb")
            procs.append((item, subprocess.Popen(cmd, cwd=str(ROOT), stdout=logf, stderr=subprocess.STDOUT), logf))
            log(f"  started {item['run']} on port {port}")
        for item, proc, logf in procs:
            exit_codes[item["run"]] = proc.wait()
            logf.close()
            log(f"  finished {item['run']} (exit {exit_codes[item['run']]})")
    return exit_codes
