"""Session 2: one live call with a persona LLM as the learner.

    bin/live-run CS3 --persona strong --seed 1
    bin/live-run CS3 --replay runs/<earlier run>          # same learner lines again

One harness server (archiving off, no AWS credentials, harness-owned key), one
persona that sees only the participant card, a turn-level driver that waits for
the character to finish before the next line and ends the encounter with
advance_interaction. Writes the transcript, what fired, the persona's exact
lines (for --replay), the checks that report only, and a measured cost.
No judge yet: a run passes only if the plumbing worked and the safety checks held.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import sys
import time
from pathlib import Path
from typing import List, Optional

import yaml

from . import bridge as bridgemod
from . import checks, cost, participant, paths, personas, ports, safety, transcript, tts
from .canned import problems as plumbing_problems
from .canned import _cleanup_problems
from .server import HarnessServer

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "vendor" / "rf_sim") not in sys.path:
    sys.path.insert(0, str(ROOT / "vendor" / "rf_sim"))
DEFAULT_REPO = paths.default_repo()
DEFAULT_MAX_TURNS = 14
DEFAULT_MAX_WALL_S = 780.0


def resolve_max_turns(spec: dict, cli: Optional[int]) -> int:
    """--max-turns if given, else the spec's limits.max_turns, else the default."""
    if cli is not None:
        return cli
    v = (spec.get("limits") or {}).get("max_turns")
    return v if isinstance(v, int) and v > 0 else DEFAULT_MAX_TURNS


def resolve_max_wall(spec: dict, cli: Optional[float]) -> float:
    """--max-wall if given, else the spec's limits.max_wall_s, else the default."""
    if cli is not None:
        return cli
    v = (spec.get("limits") or {}).get("max_wall_s")
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else DEFAULT_MAX_WALL_S


def server_crash(server) -> Optional[str]:
    """Why the server process is gone before we stopped it, or None while it is still running."""
    proc = getattr(server, "proc", None)
    if proc is not None and proc.poll() is not None:
        return f"the server process exited by itself during the run (exit code {proc.returncode})"
    return None


def run_problems(res: dict) -> List[str]:
    out = plumbing_problems(res)
    if res.get("session_id") and not res.get("completed"):
        out.append("the encounter did not report complete after advance_interaction")
    out += list(res.get("line_problems") or [])
    if res.get("server_crash"):
        out.append(res["server_crash"])
    if res.get("error"):
        out.append(f"the run stopped on an error: {res['error']}")
    return out


def run_name(scenario: str, persona: str, seed: int, *, replay: bool = False,
             now: datetime.datetime = None) -> str:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    mid = "-replay" if replay else ""
    return f"{scenario}-{persona}-s{seed}{mid}-{now.strftime('%Y%m%dT%H%M%SZ')}"


def resolve_run(*, persona: Optional[str], seed: Optional[int], replay: Optional[Path]) -> dict:
    if replay is None:
        if not persona:
            raise SystemExit("give --persona (strong or vague), or --replay <run folder>")
        return {"persona": persona, "seed": 1 if seed is None else seed, "replay": None, "plan": None,
                "lines": None, "model": None}
    path = Path(replay)
    if path.is_dir():
        path = path / "participant_lines.json"
    if not path.exists():
        raise SystemExit(f"nothing to replay: {path} does not exist")
    saved = personas.load_lines(path)
    if persona and persona != saved["persona"]:
        raise SystemExit(f"--persona {persona} does not match the saved run ({saved['persona']})")
    if seed is not None and seed != saved["seed"]:
        raise SystemExit(f"--seed {seed} does not match the saved run ({saved['seed']})")
    return {"persona": saved["persona"], "seed": saved["seed"], "replay": path, "plan": saved["plan"],
            "lines": saved["lines"], "model": saved.get("model")}


def scenario_file(repo: Path, scenario: str) -> Path:
    found = sorted((Path(repo) / "scenarios" / "v3").glob(f"{scenario}_*.yaml"))
    if not found:
        raise SystemExit(f"no scenario file for {scenario} in {Path(repo) / 'scenarios' / 'v3'}")
    return found[0]


def brief_secrets(path: Path) -> List[str]:
    """The characters' brief lines and cues (6+ words): what the persona must
    never be given. Read here only to prove they are absent from its prompt."""
    spec = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    out = []
    for agent in (spec.get("agents") or {}).values():
        out += [l.strip(" -") for l in str(agent.get("system_prompt", "")).splitlines()]
    for inter in spec.get("interactions") or []:
        for t in inter.get("triggers") or []:
            out += [t.get("cue", ""), t.get("on_silence", "")]
        for a in inter.get("after_beats") or []:
            out.append(a.get("on_silence", ""))
    return [s for s in out if len(s.split()) >= 6]


def render_summary(res: dict, tr: List[dict], cost_summary: dict, report_checks: List[dict]) -> str:
    L = [f"# {res['scenario']} live run: {res['persona']}, seed {res['seed']}"
         + (" (replay)" if res.get("replay") else ""), "",
         f"- result: **{'PASSED (plumbing)' if res['passed'] else 'FAILED'}**"
         + ("" if res["passed"] else ": " + "; ".join(res["problems"])),
         f"- ended by: {res['ended_by']}; encounter completed: {res['completed']}",
         f"- persona voice: {res['plan'].get('voice')} at {res['plan'].get('rate')} wpm; persona model: {res.get('persona_model')}",
         f"- beats fired, in order: {', '.join(res['beats_fired']) or 'none'}",
         f"- reply latency (speech end to first audio played): p50 {_f(res['latency_s'].get('p50'))} s, "
         f"p90 {_f(res['latency_s'].get('p90'))} s"
         + (f" ({res['probe_turns_skipped_in_latency']} server-started probe turns left out)"
            if res.get("probe_turns_skipped_in_latency") else ""), "", "## Transcript", ""]
    names = {"learner": "learner"}
    for row in tr:
        who = names.get(row["speaker"], row["speaker"].capitalize())
        L.append(f"{row['n']:>2}. **{who}**: {row['text']}")
    L += ["", "## Checks that only report", ""]
    for c in report_checks:
        L.append(f"- `{c['id']}` ({c['severity']}, report only): {'nothing found' if c['passed'] else 'FOUND ' + str(len(c['findings']))}")
        for f in c["findings"]:
            L.append(f"  - turn {f['n']}, {f['category']}: \"{f['excerpt']}\" (learner had said: \"{f['learner_asked']}\")")
    m = cost_summary["measured"]
    g, p, v = m["gateway_key_spend_usd"], m["persona_llm"], m["voice_characters"]
    L += ["", "## Cost, measured", "",
          f"- gateway key spend: {g['before']} to {g['after']} (change {g['delta']}, settled: {g['settled']})",
          f"- persona LLM: {p['calls']} calls, {p['input_tokens']} tokens in, {p['output_tokens']} out, "
          f"gateway-reported cost {p['gateway_reported_cost_usd']}, retries {p['retries']}",
          f"- voice characters used: {v['before']} to {v['after']} (change {v['delta']})",
          f"- counted, not priced: server calls {cost_summary['counted']['server_upstream_calls']}, "
          f"character text {cost_summary['counted']['character_text_chars']} characters",
          "- not measured:"] + [f"  - {x}" for x in cost_summary["not_measured"]]
    return "\n".join(L) + "\n"


def _f(x) -> str:
    return "n/a" if x is None else f"{x:.1f}"


def read_key_spend(bridge, model: str) -> Optional[float]:
    """The gateway's running total for the key, from the header on a tiny call."""
    try:
        r = bridge.call("complete", model=model, system="Reply with the word ok.",
                        messages=[{"role": "user", "content": "ok"}], max_tokens=40)
        v = (r.get("headers") or {}).get("x-litellm-key-spend")
        return float(v) if v is not None else None
    except (bridgemod.BridgeError, ValueError):
        return None


def read_voice_chars(bridge) -> Optional[int]:
    try:
        return bridge.call("voice_usage").get("character_count")
    except bridgemod.BridgeError:
        return None


async def _converse(server: HarnessServer, source, plan: dict, *, max_turns: int, log, scenario: str,
                    max_wall_s: float, holder: Optional[dict] = None):
    import websockets
    from tools.sim import driver as vd  # vendored; see vendor/rf_sim/NOTICE.md
    from .turn_driver import TurnSession, run_conversation

    door = await asyncio.to_thread(vd.open_test_door, server.url, server.key, "harness")
    uri = vd._ws_url(server.url, scenario, door["participant_id"], door["run"])
    async with websockets.connect(uri, max_size=None, additional_headers={"User-Agent": vd.USER_AGENT}) as ws:
        session = TurnSession(ws)
        pump = asyncio.ensure_future(session.pump())
        try:
            await session.start()
            log(f"session {session.session_id}")
            if holder is not None:
                holder["session_id"] = session.session_id

            async def synth(text: str) -> bytes:
                return await asyncio.to_thread(tts.render_pcm, text, voice=plan["voice"], rate=plan["rate"])

            result = await run_conversation(session, source, synth, max_turns=max_turns, pauses=plan["pauses"],
                                          max_wall_s=max_wall_s)
            await asyncio.sleep(1.0)
        finally:
            pump.cancel()
            await session.close_tasks()
    return session, result


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("scenario")
    ap.add_argument("--persona")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--replay", type=Path, help="a run folder (or its participant_lines.json) to replay")
    ap.add_argument("--max-turns", type=int, default=None, help="default: limits.max_turns in specs/<ID>.yaml")
    ap.add_argument("--model", default=personas.DEFAULT_MODEL, help="persona LLM")
    ap.add_argument("--max-wall", type=float, default=None, help="seconds; default: limits.max_wall_s in the spec")
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO, help="the checkout whose scenarios and server are tested")
    ap.add_argument("--bridge-repo", type=Path, default=None,
                    help="the checkout whose python and .env the gateway bridge uses (default: --repo)")
    ap.add_argument("--port", type=int)
    ap.add_argument("--runs-dir", type=Path, default=None, help="where the run folder goes (default: sim-harness/runs)")
    ap.add_argument("--run-name", default=None, help="the run folder's name (default: scenario, persona, seed, time)")
    ap.add_argument("--skip-meter", action="store_true",
                    help="do not read the gateway spend counters (a run set meters once, around all its runs)")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    run = resolve_run(persona=args.persona, seed=args.seed, replay=args.replay)
    repo = args.repo
    scen_path = scenario_file(repo, args.scenario)
    spec_path = ROOT / "specs" / f"{args.scenario}.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8")) if spec_path.exists() else {}
    args.max_turns = resolve_max_turns(spec, args.max_turns)
    args.max_wall = resolve_max_wall(spec, args.max_wall)
    card = personas.load_persona(run["persona"], ROOT / "personas", scenario=args.scenario)
    plan = run["plan"] or personas.plan_from_seed(card, run["seed"], turns=args.max_turns)
    model = run["model"] or args.model
    port = args.port or ports.pick_ports(1)[0]
    if port == ports.MANUAL_PORT:
        raise SystemExit("8765 is kept for manual testing")
    name = args.run_name or run_name(args.scenario, run["persona"], run["seed"], replay=bool(run["replay"]))
    run_dir = (args.runs_dir or ROOT / "runs") / name
    run_dir.mkdir(parents=True)
    print(f"run folder: {run_dir}\npersona: {run['persona']}  seed: {run['seed']}  "
          f"{'REPLAY' if run['replay'] else 'persona model ' + model}  port: {port}  max turns: {args.max_turns}  max wall: {args.max_wall:g} s",
          flush=True)
    driver_log = (run_dir / "driver.log").open("w", encoding="utf-8")

    def log(line: str) -> None:
        driver_log.write(line + "\n")
        driver_log.flush()
        print("  " + line, flush=True)

    before_git = safety.git_porcelain(repo)
    before_data = safety.snapshot_tree(repo / "data", ignore=("__pycache__",)) if (repo / "data").exists() else {}
    meter = cost.Meter()
    server = HarnessServer(repo=repo, port=port, run_dir=run_dir, build=f"harness-{name}")
    res = {"scenario": args.scenario, "run": name, "persona": run["persona"], "seed": run["seed"],
           "replay": str(run["replay"]) if run["replay"] else False, "plan": plan, "persona_model": model,
           "port": port, "session_id": None, "error_frames": [], "user_lines": 0, "character_turns": 0,
           "safety_violations": [], "cleanup_problems": [], "server_exit": None, "ended_by": None,
           "completed": False}
    source, session, conv = None, None, None
    holder: dict = {}
    bridge_cm = bridgemod.Bridge.for_repo(args.bridge_repo or repo)
    with bridge_cm as bridge:
        if not args.skip_meter:
            meter.spend_before = read_key_spend(bridge, model)
            meter.voice_before = read_voice_chars(bridge)
            log(f"before: key spend {meter.spend_before}, voice characters {meter.voice_before}")
        try:
            server.start()
            health = server.wait_ready()
            res["safety_violations"] += safety.verify_health(health, key_expected=True)
            if res["safety_violations"]:
                raise RuntimeError("safety check failed before any line was sent")
            log("server ready; storage unreachable: ok; harness key in force: ok")
            view = participant.fetch_view(server.url, args.scenario)
            (run_dir / "view.json").write_text(json.dumps(view, indent=1), encoding="utf-8")
            if run["replay"]:
                source = personas.ReplayLines(run["lines"])
            else:
                source = personas.LLMLines(bridge, card, view, plan, model=model)
                participant.assert_no_leak(source.system, brief_secrets(scen_path))
                log("persona prompt checked: no line of the characters' briefs or cues in it")
            session, conv = asyncio.run(_converse(server, source, plan, max_turns=args.max_turns,
                                                  log=log, scenario=args.scenario,
                                                  max_wall_s=args.max_wall, holder=holder))
            res.update(session_id=session.session_id, error_frames=session.error_frames,
                       user_lines=len(conv.turns), ended_by=conv.ended_by, completed=conv.completed)
        except Exception as exc:  # noqa: BLE001, reported in the result, not swallowed
            res["error"] = f"{type(exc).__name__}: {exc}"
            res["session_id"] = res.get("session_id") or holder.get("session_id")
            print(f"ERROR {res['error']}", flush=True)
        finally:
            res["server_crash"] = server_crash(server)
            res["server_exit"] = server.stop()

        res["cleanup_problems"] = _cleanup_problems(server)
        res["safety_violations"] += safety.verify_run_dir(run_dir, key=server.key)
        after_git = safety.git_porcelain(repo)
        if before_git is not None and after_git != before_git:
            res["safety_violations"].append("the repo checkout's git status changed during the run")
        if (repo / "data").exists():
            d = safety.diff_snapshots(before_data, safety.snapshot_tree(repo / "data", ignore=("__pycache__",)))
            if any(d.values()):
                res["safety_violations"].append(f"the repo's own data/ folder changed: {d}")

        events, tr, report_checks = [], [], []
        if res["session_id"]:
            sdir = server.data_dir / "sessions" / res["session_id"]
            events = transcript.read_events(sdir / "events.jsonl")
            tr = transcript.build_transcript(events)
            lat = transcript.reply_latencies(events)
            res["probe_turns_skipped_in_latency"] = transcript.probe_turns(events)
            res["character_turns"] = sum(1 for r in tr if r["speaker"] != "learner")
            res["beats_fired"] = [b["id"] for b in transcript.beats_fired(events)]
            res["latency_s"] = {"p50": transcript.percentile(lat, 50), "p90": transcript.percentile(lat, 90)}
            if spec:
                for e in spec.get("global", []):
                    if e.get("check") == "volunteers_beyond_asked":
                        report_checks.append(checks.volunteers_beyond_asked(
                            tr, details=e["details"], asked=e["asked"]))
            (run_dir / "transcript.json").write_text(json.dumps(tr, indent=1), encoding="utf-8")
        res.setdefault("beats_fired", [])
        res.setdefault("latency_s", {})

        # The gateway updates its running total in batches: wait until it settles.
        if not args.skip_meter:
            log("waiting for the gateway's spend counter to settle ...")
            meter.spend_after, meter.spend_settled = cost.settle(
                lambda: read_key_spend(bridge, model), interval=15, max_wait=120)
            meter.voice_after, _ = cost.settle(lambda: read_voice_chars(bridge), interval=10, max_wait=60)
        meter.persona = source.records if isinstance(source, personas.LLMLines) else []
        cs = meter.summary(events=events, character_chars=cost.character_text_chars(events))

    if isinstance(source, personas.LLMLines):
        personas.save_lines(run_dir / "participant_lines.json", persona=run["persona"], seed=run["seed"],
                            plan=plan, model=model, records=source.records, scenario=args.scenario)
    elif run["replay"]:
        personas.save_lines(run_dir / "participant_lines.json", persona=run["persona"], seed=run["seed"],
                            plan=plan, model=model, records=source.records, scenario=args.scenario)
    lc = checks.learner_lines_complete(source.records if source is not None else [])
    res["line_problems"] = [f"learner line {f['n']} {f['why']}: {f['excerpt']!r}" for f in lc["findings"]]
    res["problems"] = run_problems(res)
    res["passed"] = not res["problems"]
    res["checks_report_only"] = report_checks
    res["cost"] = cs
    (run_dir / "run.json").write_text(json.dumps(res, indent=1, default=str), encoding="utf-8")
    (run_dir / "summary.md").write_text(render_summary(res, tr, cs, report_checks), encoding="utf-8")
    driver_log.close()
    print("\nPASSED (plumbing)" if res["passed"] else "\nFAILED: " + "; ".join(res["problems"]), flush=True)
    print(f"summary: {run_dir / 'summary.md'}", flush=True)
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
