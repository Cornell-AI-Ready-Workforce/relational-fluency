"""/test-scenario <ID>: plan the run set, run it three at a time, judge it, write the report.

    bin/test-scenario CS3                 # --quick (the default): every persona once
    bin/test-scenario CS3 --full          # before a deploy: strong and weak x3, the rest x2
    bin/test-scenario CS3 --dry-run       # show the plan and time, run nothing
    bin/test-scenario CS3 --repo /scratch/copy --label "old CS3" --expect-known-bad

Only local servers on ports from 8801, archiving off, no AWS credentials, never port 8765.
It reads the scenario from --repo and never writes to it.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import List, Optional

import yaml

from . import bridge as bridgemod
from . import checks, cost, evaluate, judge, paths, personas, report, runset, selftest, transcript, tts, verdict
from .live_run import DEFAULT_REPO, ROOT, read_key_spend, read_voice_chars, scenario_file

CHARACTER_MODELS = ["nto.gemini-4-argon"]
EXIT = {"READY": 0, "NOT READY": 1, "INCONCLUSIVE": 3}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def build_label(repo: Path, *, given: Optional[str]) -> str:
    if given:
        return given
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    if r.returncode != 0:
        return f"{repo} (not a git checkout)"
    dirty = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout.strip()
    return f"working tree of {repo.name} at {r.stdout.strip()}" + ("-dirty (uncommitted changes)" if dirty else "")


def beats_in_scenario(path: Path) -> List[str]:
    spec = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return [t["id"] for i in spec.get("interactions", []) for t in i.get("triggers", [])]


def beats_in_spec(spec: dict) -> List[str]:
    exps = list(spec.get("card", [])) + list(spec.get("global", [])) + \
        [e for p in spec["personas"].values() for e in p.get("expect", [])]
    out = []
    for e in exps:
        for k in ("beat", "id_", "first", "then"):
            if e.get(k) and e[k] not in out:
                out.append(e[k])
    return out


class CountingBridge:
    """Wraps a Bridge and adds up the judge's token usage."""

    def __init__(self, inner):
        self.inner = inner
        self.usage = {"calls": 0, "input_tokens": 0, "output_tokens": 0}

    def call(self, op, **kw):
        r = self.inner.call(op, **kw)
        if op == "complete":
            u = r.get("usage") or {}
            self.usage["calls"] += 1
            self.usage["input_tokens"] += u.get("input_tokens") or 0
            self.usage["output_tokens"] += u.get("output_tokens") or 0
        return r


def load_eval_inputs(run: dict, run_dir: Path) -> dict:
    """Add what the checks need to a loaded run: events, the learner lines, error frames, latencies."""
    sessions = sorted((Path(run_dir) / "data" / "sessions").glob("*/events.jsonl")) if (Path(run_dir) / "data").exists() else []
    events = transcript.read_events(sessions[0]) if sessions else []
    lines = Path(run_dir) / "participant_lines.json"
    records = json.loads(lines.read_text(encoding="utf-8")).get("lines", []) if lines.exists() else []
    res = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8")) if (Path(run_dir) / "run.json").exists() else {}
    tokens = {"calls": len(records), "input_tokens": sum(r.get("input_tokens") or 0 for r in records),
              "output_tokens": sum(r.get("output_tokens") or 0 for r in records)}
    run.update(events=events, records=records, error_frames=res.get("error_frames", []),
               latencies=transcript.reply_latencies(events), participant_tokens=tokens)
    return run


def _counts(rows: List[dict]) -> dict:
    c = {"pass": 0, "fail": 0, "na": 0}
    for r in rows:
        c[r["status"] if r["status"] in c else "na"] += 1
    return c


def agreement_summary(rows: List[dict]) -> dict:
    """How far the judge's reads agreed on the questions that can decide a verdict (`must` and `never`, LLM-judged)."""
    judged = [r for r in rows if r.get("kind") == "llm" and r.get("severity") in judge.ALWAYS_REREAD and r.get("votes")]
    split = [r for r in judged if len(set(r["votes"])) > 1]
    return {"reads": max((len(r["votes"]) for r in judged), default=0), "questions": len(judged),
            "unanimous": len(judged) - len(split),
            "split": [{"id": r["id"], "severity": r["severity"], "persona": r.get("persona"), "seed": r.get("seed"),
                       "run": r.get("run"), "votes": r["votes"], "status": r["status"]} for r in split]}


def assemble(*, spec: dict, spec_path: Path, scenario_path: Path, runs: List[dict], view: Optional[dict], bridge,
             judge_model: str, judge_differs: bool, persona_model: str, selftest: Optional[dict], label: str,
             mode: str, set_name: str, wall_s: float, cost_meter: dict) -> dict:
    scenario_text = Path(scenario_path).read_text(encoding="utf-8")
    for r in runs:
        if r["ok"]:
            r["rows"] = evaluate.evaluate_rows(
                spec, r["persona"], seed=r["seed"], run=r["run"], bridge=bridge, model=judge_model,
                transcript=r["transcript"], events=r["events"], view=view, records=r["records"],
                error_frames=r["error_frames"], latencies=r["latencies"], scenario_text=scenario_text)
        r["counts"] = _counts(r.get("rows", []))
    card_rows = evaluate.evaluate_card(spec, view, bridge=bridge, model=judge_model) if view else []
    safety = runset.safety_problems(runs)
    decision = verdict.decide(
        [{"persona": r["persona"], "seed": r["seed"], "run": r["run"], "ok": r["ok"], "problems": r["problems"],
          "rows": r.get("rows", [])} for r in runs],
        card_rows=card_rows, safety_problems=safety,
        selftest_passed=(selftest["passed"] if selftest is not None else None),
        spec_hash=spec.get("reviewed_scenario_sha256"), scenario_hash=sha256_file(scenario_path),
        beats_in_scenario=beats_in_scenario(scenario_path), beats_in_spec=beats_in_spec(spec))
    pt = {"calls": sum(r.get("participant_tokens", {}).get("calls", 0) for r in runs),
          "input_tokens": sum(r.get("participant_tokens", {}).get("input_tokens", 0) for r in runs),
          "output_tokens": sum(r.get("participant_tokens", {}).get("output_tokens", 0) for r in runs)}
    m = cost_meter
    spend = {"before": m.get("spend_before"), "after": m.get("spend_after"), "delta": None, "settled": m.get("spend_settled")}
    if spend["before"] is not None and spend["after"] is not None:
        spend["delta"] = round(spend["after"] - spend["before"], 8)
    voice = {"before": m.get("voice_before"), "after": m.get("voice_after"), "delta": None}
    if voice["before"] is not None and voice["after"] is not None:
        voice["delta"] = voice["after"] - voice["before"]
    return {
        "scenario": spec["scenario"], "set": set_name, "mode": mode, "label": label,
        "scenario_sha256": sha256_file(scenario_path), "spec_sha256": sha256_file(spec_path),
        "judge_model": judge_model, "judge_differs": judge_differs, "persona_model": persona_model, "wall_s": wall_s,
        "decision": decision, "runs": runs,
        "safety": {"ok": not safety, "problems": safety, "archive_off": bool(runs) and not safety,
                   "aws_free_env": bool(runs) and not safety},
        "cost": {"measured": {"gateway_key_spend_usd": spend, "persona_llm": pt, "voice_characters": voice},
                 "judge": bridge.usage if hasattr(bridge, "usage") else {},
                 "not_measured": ["tokens and price of the servers' own gateway calls (speech-to-text, the characters' replies, "
                                  "steering): the servers record only that each call happened",
                                  "the gateway key's spend counter has not moved in earlier measurements, so a zero change "
                                  "may mean unpriced models, not no usage"]},
        "selftest": selftest,
        "agreement": agreement_summary([x for r in runs for x in r.get("rows", [])] + list(card_rows)),
    }


def collect_runs(plan: List[dict], set_dir: Path, codes: dict):
    """Load every planned run from its folder (a run whose runner crashed is a failed run) and the card view."""
    runs, view = [], None
    for item in plan:
        rd = Path(set_dir) / item["run"]
        r = runset.load_run(rd, persona=item["persona"], seed=item["seed"], exit_code=codes.get(item["run"]))
        if rd.exists():
            load_eval_inputs(r, rd)
        runs.append(r)
        if view is None and (rd / "view.json").exists():
            view = json.loads((rd / "view.json").read_text(encoding="utf-8"))
    return runs, view


def print_plan(plan, est, workers):
    print(f"plan: {est['runs']} run(s), {workers} at a time, {est['batches']} batch(es), about {est['minutes']} minutes of wall time")
    for p in plan:
        print(f"  {p['run']}")
    print(f"persona LLM calls about {est['persona_calls_approx']}; judge calls about {est['runs'] * 2 + 6} "
          "(the gateway key spend counter does not report on this key, so cost is measured as tokens and characters)")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("scenario")
    ap.add_argument("--quick", action="store_true", help="every persona once (the default)")
    ap.add_argument("--full", action="store_true", help="strong and weak x3, the rest x2: run before a deploy")
    ap.add_argument("--personas", help="comma-separated subset")
    ap.add_argument("--base-seed", type=int, default=1)
    ap.add_argument("--repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--bridge-repo", type=Path, default=DEFAULT_REPO)
    ap.add_argument("--label", help="how to describe the scenario text in the report (for scratch copies)")
    ap.add_argument("--out", type=Path, default=ROOT / "runs")
    ap.add_argument("--workers", type=int, default=runset.WORKERS)
    ap.add_argument("--max-wall", type=float, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--port-base", type=int, default=None,
                    help="first port the runs look at (default 8801); use another range if a second harness is running")
    ap.add_argument("--reuse-runs", type=Path, metavar="SET_DIR",
                    help="judge and report the runs already in this set folder instead of running them again")
    ap.add_argument("--no-selftest", action="store_true", help="skip the judge self-test (the report says so)")
    ap.add_argument("--expect-known-bad", action="store_true",
                    help="the scenario text is a known-bad one: check the set catches its known problems")
    a = ap.parse_args(argv)

    spec_path = ROOT / "specs" / f"{a.scenario}.yaml"
    if not spec_path.exists():
        print(f"no spec for {a.scenario}: {spec_path} does not exist. Write one first; I will not invent one.")
        return 2
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    mode = runset.resolve_mode(quick=a.quick, full=a.full)
    plan = runset.plan_runs(spec, mode, base_seed=a.base_seed,
                            personas=a.personas.split(",") if a.personas else None)
    if a.workers < 1 or a.workers > 3:
        raise SystemExit("--workers must be 1 to 3 (the voice service allows three at a time)")
    scenario_path = scenario_file(a.repo, a.scenario)
    est = runset.estimate(plan, workers=a.workers)
    print(f"{a.scenario} {mode}: scenario {scenario_path}")
    print_plan(plan, est, a.workers)
    if a.dry_run:
        return 0

    for repo in {a.repo, a.bridge_repo}:
        paths.require_repo(repo)
    if a.port_base:
        os.environ["RFH_PORT_BASE"] = str(a.port_base)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    set_name = f"{a.scenario}-{mode}-{stamp}"
    set_dir = a.reuse_runs or (a.out / set_name)
    if a.reuse_runs:
        set_name = a.reuse_runs.name
    else:
        set_dir.mkdir(parents=True)
    started = time.time()
    ctx = dict(a=a, spec=spec, spec_path=spec_path, scenario_path=scenario_path, plan=plan, mode=mode,
               set_name=set_name, set_dir=set_dir, started=started)
    try:
        return _run_set(**ctx)
    except Inconclusive as exc:
        reasons = [str(exc)]
    except Exception as exc:  # noqa: BLE001, anything else is a harness fault: say so, keep the traceback in a log
        reasons = [f"harness error: {type(exc).__name__}: {exc}"]
        (set_dir / "harness-error.log").write_text(traceback.format_exc(), encoding="utf-8")
        reasons.append(f"the full traceback is in {set_dir / 'harness-error.log'}")
    md, js = report.render_inconclusive(scenario=a.scenario, set_name=set_name, mode=mode, reasons=reasons,
                                        label=build_label(a.repo, given=a.label))
    (set_dir / "report.md").write_text(md, encoding="utf-8")
    (set_dir / "report.json").write_text(json.dumps(js, indent=1), encoding="utf-8")
    print("\nVERDICT: INCONCLUSIVE")
    for r in reasons:
        print(f"  - {r}")
    print(f"report: {set_dir / 'report.md'}")
    return EXIT["INCONCLUSIVE"]


class Inconclusive(Exception):
    """The set cannot be judged. The message is the reason, and it is shown to the user as written."""


def _run_set(*, a, spec, spec_path, scenario_path, plan, mode, set_name, set_dir, started) -> int:
    with bridgemod.Bridge.for_repo(a.bridge_repo) as raw_bridge:
        bridge = CountingBridge(raw_bridge)
        models = raw_bridge.call("models")["ids"]
        judge_model, differs = judge.select_model(models, avoid=CHARACTER_MODELS + [personas.DEFAULT_MODEL],
                                                  fallback=CHARACTER_MODELS[0])
        print(f"judge model: {judge_model} ({'different from' if differs else 'same as'} the characters)")
        st = None
        if not a.no_selftest:
            print("judge self-test ...", flush=True)
            try:
                st = selftest.run(bridge, judge_model)
            except Exception as exc:  # noqa: BLE001
                raise Inconclusive(f"the judge self-test could not run: {type(exc).__name__}: {exc}") from exc
            print(f"  {'passed' if st['passed'] else 'FAILED'} ({st['cases']} planted cases)")
            for p in st["problems"]:
                print(f"  - {p}")
            if not st["passed"]:
                raise Inconclusive("the judge self-test failed, so no run was started and nothing was judged: "
                                   + "; ".join(st["problems"]))
        meter = {}
        if not a.reuse_runs:
            ok, msg = tts.preflight()
            if not ok:
                raise Inconclusive(msg)
            print(msg)
        if a.reuse_runs:
            print(f"re-assembling the runs already in {set_dir}; nothing is run", flush=True)
            codes = {}
        else:
            meter = {"spend_before": read_key_spend(raw_bridge, judge_model), "voice_before": read_voice_chars(raw_bridge)}
            print(f"before: key spend {meter['spend_before']}, voice characters {meter['voice_before']}")
            print("running ...", flush=True)
            codes = runset.execute(plan, scenario=a.scenario, repo=a.repo, bridge_repo=a.bridge_repo, set_dir=set_dir,
                                   max_wall=a.max_wall, workers=a.workers)
            print("waiting for the gateway's spend counter to settle ...", flush=True)
            meter["spend_after"], meter["spend_settled"] = cost.settle(lambda: read_key_spend(raw_bridge, judge_model),
                                                                       interval=15, max_wait=120)
            meter["voice_after"], _ = cost.settle(lambda: read_voice_chars(raw_bridge), interval=10, max_wait=60)
        runs, view = collect_runs(plan, set_dir, codes)
        persona_model = next((r.get("persona_model") for r in runs if r.get("persona_model")), personas.DEFAULT_MODEL)
        print("judging ...", flush=True)
        rep = assemble(spec=spec, spec_path=spec_path, scenario_path=scenario_path, runs=runs, view=view, bridge=bridge,
                       judge_model=judge_model, judge_differs=differs, persona_model=persona_model, selftest=st,
                       label=build_label(a.repo, given=a.label), mode=mode, set_name=set_name,
                       wall_s=time.time() - started, cost_meter=meter)
    (set_dir / "report.md").write_text(report.render_markdown(rep), encoding="utf-8")
    rj = report.to_json(rep)
    (set_dir / "report.json").write_text(json.dumps(rj, indent=1, default=str), encoding="utf-8")
    d = rep["decision"]
    v = d["verdict"]
    print(f"\nVERDICT: {v}")
    if v == "INCONCLUSIVE":
        for r in d["reasons"]:
            print(f"  - {r}")
        for fr in d["failed_runs"]:
            print(f"  - {fr['persona']} seed {fr['seed']} ({fr['run']}): {'; '.join(fr['problems']) or 'no detail'}")
        for sp in rep["safety"]["problems"]:
            print(f"  - safety: {sp}")
    for f in d["failures"]:
        print(f"  - {f['id']} ({f['severity']}) {f['persona']} seed {f['seed']}: {f.get('why', '')}")
    print(f"report: {set_dir / 'report.md'}")
    if a.expect_known_bad:
        res = selftest.check_known_bad(rj, selftest.known_bad(a.scenario))
        (set_dir / "known_bad_check.json").write_text(json.dumps(res, indent=1), encoding="utf-8")
        print(f"KNOWN-BAD SELF-TEST: {'PASSED' if res['passed'] else 'FAILED'}")
        for p in res["problems"]:
            print(f"  - {p}")
        return 0 if res["passed"] else 4
    return EXIT[v]


if __name__ == "__main__":
    sys.exit(main())
