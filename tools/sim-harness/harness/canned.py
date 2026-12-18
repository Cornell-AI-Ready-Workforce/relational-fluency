"""Session 1: one canned-lines run, end to end.

    bin/canned-run CS3

Starts one harness server (archiving off, no AWS credentials, harness-owned key),
plays the canned learner lines through the vendored driver, closes the socket,
stops the server by its PID, then checks: the safety rules held, the repo
checkout did not change, and nothing is left running. No judge yet: a run
passes only if the plumbing worked.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import sys
import time
from pathlib import Path
from typing import List

import yaml

from . import linebank, paths, ports, safety, transcript
from .server import HarnessServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "vendor" / "rf_sim") not in sys.path:
    sys.path.insert(0, str(ROOT / "vendor" / "rf_sim"))
DEFAULT_REPO = paths.default_repo()


def run_name(scenario: str, now: datetime.datetime = None) -> str:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return f"{scenario}-canned-{now.strftime('%Y%m%dT%H%M%SZ')}"


def load_script(scenario: str) -> List[dict]:
    path = ROOT / "canned" / f"{scenario}.yaml"
    if not path.exists():
        raise SystemExit(f"no canned lines for {scenario}: {path} does not exist")
    return yaml.safe_load(path.read_text(encoding="utf-8"))["lines"]


def problems(r: dict) -> List[str]:
    out = []
    if not r.get("session_id"):
        out.append("no session: the server never sent a session frame")
    if r.get("error_frames"):
        out.append(f"error frames from the server: {r['error_frames'][:3]}")
    if not r.get("user_lines"):
        out.append("line not heard: the driver sent none")
    if not r.get("character_turns"):
        out.append("no character reply recorded")
    out += [f"safety: {v}" for v in r.get("safety_violations", [])]
    out += [f"cleanup: {v}" for v in r.get("cleanup_problems", [])]
    return out


def _cleanup_problems(server: HarnessServer) -> List[str]:
    out = []
    if server.proc is not None and server.proc.poll() is None:
        out.append(f"process {server.proc.pid} still running")
    deadline = time.time() + 5
    while time.time() < deadline and not ports.is_free(server.port):
        time.sleep(0.2)
    if not ports.is_free(server.port):
        out.append(f"port {server.port} still bound")
    return out


async def _drive(server: HarnessServer, scenario: str, script: List[dict], log) -> dict:
    from tools.sim import driver, stim  # vendored; see vendor/rf_sim/NOTICE.md

    bank = linebank.build_bank(script)
    steps = linebank.steps_for(script)
    with linebank.installed(stim, bank):
        return await driver.run(server.url, scenario, steps, key=server.key,
                                tester="harness", log=log)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("scenario", help="scenario id with a canned/<ID>.yaml, e.g. CS3")
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)

    script = load_script(args.scenario)
    port = args.port or ports.pick_ports(1)[0]
    if port == ports.MANUAL_PORT:
        raise SystemExit("8765 is kept for manual testing")
    name = run_name(args.scenario)
    run_dir = ROOT / "runs" / name
    run_dir.mkdir(parents=True)
    print(f"run folder: {run_dir}\nport: {port}\nlines: {len(script)}", flush=True)

    repo = args.repo
    before_git = safety.git_porcelain(repo)
    before_data = safety.snapshot_tree(repo / "data", ignore=("__pycache__",)) if (repo / "data").exists() else {}

    server = HarnessServer(repo=repo, port=port, run_dir=run_dir, build=f"harness-{name}")
    res = {"scenario": args.scenario, "run": name, "port": port, "session_id": None,
           "error_frames": [], "user_lines": 0, "character_turns": 0,
           "safety_violations": [], "cleanup_problems": [], "server_exit": None}
    driver_log = (run_dir / "driver.log").open("w", encoding="utf-8")

    def log(line: str) -> None:
        driver_log.write(line + "\n")
        driver_log.flush()
        print(line, flush=True)

    try:
        server.start()
        health = server.wait_ready()
        res["safety_violations"] += safety.verify_health(health, key_expected=True)
        if res["safety_violations"]:
            raise RuntimeError("safety check failed before any line was sent")
        log(f"server ready on {server.url}; storage unreachable: ok; harness key in force: ok")
        timeline = asyncio.run(_drive(server, args.scenario, script, log))
        (run_dir / "timeline.json").write_text(json.dumps(timeline, indent=1, default=str), encoding="utf-8")
        res.update(session_id=timeline.get("session_id"), error_frames=timeline.get("error_frames", []),
                   user_lines=len(timeline.get("lines", [])), completed=timeline.get("completed"),
                   closed_by_server=timeline.get("closed_by_server"))
    except Exception as exc:  # noqa: BLE001, reported in the result, not swallowed
        res["error"] = f"{type(exc).__name__}: {exc}"
        print(f"ERROR {res['error']}", flush=True)
    finally:
        res["server_exit"] = server.stop()
        driver_log.close()

    res["cleanup_problems"] = _cleanup_problems(server)
    res["safety_violations"] += safety.verify_run_dir(run_dir, key=server.key)
    after_git = safety.git_porcelain(repo)
    if before_git is not None and after_git != before_git:
        res["safety_violations"].append("the repo checkout's git status changed during the run")
    if (repo / "data").exists():
        d = safety.diff_snapshots(before_data, safety.snapshot_tree(repo / "data", ignore=("__pycache__",)))
        if any(d.values()):
            res["safety_violations"].append(f"the repo's own data/ folder changed: {d}")
    if res["session_id"]:
        sdir = server.data_dir / "sessions" / res["session_id"]
        events = transcript.read_events(sdir / "events.jsonl")
        tr = transcript.build_transcript(events)
        lat = transcript.reply_latencies(events)
        res["character_turns"] = sum(1 for row in tr if row["speaker"] != "learner")
        res["beats_fired"] = [b["id"] for b in transcript.beats_fired(events)]
        res["latency_s"] = {"p50": transcript.percentile(lat, 50), "p90": transcript.percentile(lat, 90)}
        res["session_dir"] = str(sdir)
        (run_dir / "transcript.json").write_text(json.dumps(tr, indent=1), encoding="utf-8")
    res["problems"] = problems(res)
    res["passed"] = not res["problems"]
    (run_dir / "run.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    print("\nPASSED" if res["passed"] else "\nFAILED: " + "; ".join(res["problems"]), flush=True)
    print(f"result: {run_dir / 'run.json'}", flush=True)
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
