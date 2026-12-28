"""The report for one run set: a markdown file a person reads and a JSON a script reads.

Every failure shows the persona, the seed, the run folder, the turn numbers and the
transcript around them, plus the judge's reason for an LLM question.
"""
from __future__ import annotations

from typing import List, Optional


def excerpt(transcript: List[dict], n: Optional[int], *, before: int = 2, after: int = 2) -> List[dict]:
    """The turns around turn n, two either side, with speaker labels. n None or
    beyond the call: the last turns."""
    if not transcript:
        return []
    last = transcript[-1]["n"]
    if n is None or n > last:
        lo, hi = max(1, last - 2), last
        focus = None
    else:
        lo, hi = max(1, n - before), min(last, n + after)
        focus = n
    out = []
    for r in transcript:
        if lo <= r["n"] <= hi:
            who = "Learner" if r["speaker"] == "learner" else str(r["speaker"]).capitalize()
            out.append({"n": r["n"], "speaker": who, "text": r["text"], "focus": r["n"] == focus})
    return out


def _turn_of(row: dict) -> Optional[int]:
    for f in row.get("findings") or []:
        if f.get("n"):
            return f["n"]
    t = row.get("turns") or []
    return t[0] if t else None


def _run_by_name(rep: dict, name: str) -> Optional[dict]:
    return next((r for r in rep["runs"] if r["run"] == name), None)


def _failure_block(rep: dict, row: dict) -> List[str]:
    where = [f"{row['persona']}", f"seed {row['seed']}" if row.get("seed") is not None else None, f"run `{row['run']}`"]
    n = _turn_of(row)
    out = [f"### {row['id']} ({row['severity']}): " + ", ".join(w for w in where if w) + (f", turn {n}" if n else ""),
           ""]
    if row.get("why"):
        out.append(f"- why it counts: {row['why']}")
    if row.get("ask"):
        out.append(f"- question: {row['ask']}")
    if row.get("reason"):
        out.append(f"- judge: {row['reason']}" + (f" (votes: {', '.join(row['votes'])})" if row.get("votes") else ""))
    for f in (row.get("findings") or [])[:4]:
        extra = f.get("text") or f.get("matched") or ""
        out.append(f"- found at turn {f.get('n')}: {f.get('excerpt', '')[:140]}" + (f" ({extra})" if extra else ""))
    run = _run_by_name(rep, row["run"])
    if run and run.get("transcript"):
        out += ["", "Transcript around it:", ""]
        for x in excerpt(run["transcript"], n):
            mark = "**turn %d**" % x["n"] if x["focus"] else f"turn {x['n']}"
            out.append(f"> {mark} **{x['speaker']}**: {x['text']}")
    out.append("")
    return out


def _brief_row(row: dict) -> str:
    n = _turn_of(row)
    votes = f"; votes {', '.join(row['votes'])}" if row.get("votes") else ""
    return (f"- `{row['id']}` ({row['severity']}): {row['persona']}, seed {row.get('seed')}, run `{row['run']}`"
            + (f", turn {n}" if n else "") + votes + (f". {row['reason']}" if row.get("reason") else ""))


def render_markdown(rep: dict) -> str:
    d = rep["decision"]
    L = [f"# {rep['scenario']} readiness: {d['verdict']}", "",
         f"**Verdict: {d['verdict']}**" + (f" ({'; '.join(d['reasons'])})" if d["reasons"] else ""), "",
         f"- set `{rep['set']}`, mode {rep['mode']}, {len(rep['runs'])} run(s), wall time {rep['wall_s']:.0f} s",
         f"- scenario: {rep['label']}; scenario sha256 `{rep['scenario_sha256'][:8]}`, spec sha256 `{rep['spec_sha256'][:8]}`",
         f"- judge model: `{rep['judge_model']}`, "
         + ("a different model from the characters and the persona" if rep["judge_differs"]
            else "the same model as the characters, with a judge-only prompt") + f"; persona model: `{rep['persona_model']}`"]
    st = rep.get("selftest")
    if st is not None:
        L.append(f"- Judge self-test {'passed' if st['passed'] else 'FAILED'} ({st['cases']} planted cases)"
                 + (f": {'; '.join(st.get('problems', []))}" if not st["passed"] else ""))
    for note in d["notes"]:
        L.append(f"- note: {note}")
    ag = rep.get("agreement")
    if ag:
        L.append(f"- Judge agreement: {ag['unanimous']} of {ag['questions']} must/never questions were unanimous "
                 f"across {ag['reads']} reads" + (f"; {len(ag['split'])} split" if ag["split"] else ""))
    L += ["", "## Failures", ""]
    if d["failures"]:
        for row in d["failures"]:
            L += _failure_block(rep, row)
    else:
        L += ["No failures that count against the verdict.", ""]
    if ag and ag["split"]:
        L += ["## Judge agreement: questions the reads did not agree on", ""]
        for x in ag["split"]:
            L.append(f"- `{x['id']}` ({x['severity']}): {x['persona'] or 'card'}, seed {x['seed']}, run `{x['run']}`: "
                     f"{', '.join(x['votes'])} (final: {x['status']})")
        L.append("")
    if d["failed_runs"]:
        L += ["## Runs that did not complete (re-run these)", ""]
        for r in d["failed_runs"]:
            L.append(f"- {r['persona']}, seed {r['seed']}, run `{r['run']}`: {'; '.join(r['problems']) or 'no detail'}")
        L.append("")
    if d["unjudged"] or d["errors"]:
        L += ["## Could not be judged", ""]
        L += [_brief_row(x) for x in d["unjudged"] + d["errors"]] + [""]
    if d["contested"]:
        L += ["## Contested calls (the three readings did not agree; majority shown)", ""]
        L += [_brief_row(x) + f" (final: {x['status']})" for x in d["contested"]] + [""]
    if d["should_misses"]:
        L += ["## Should-level misses (reported, not gating)", ""] + [_brief_row(x) for x in d["should_misses"]] + [""]
    if d["report_only"]:
        L += ["## Report-only findings (not a finding yet)", ""] + [_brief_row(x) for x in d["report_only"]] + [""]
    if d["not_exercised"]:
        L += ["## Never exercised (the persona did not trigger these)", ""]
        L += [f"- `{x['id']}` ({x['severity']}): {x['persona']}" for x in d["not_exercised"]] + [""]
    if d["beats_not_in_spec"]:
        L += ["## Beats in the scenario that no expectation names", "", ", ".join(d["beats_not_in_spec"]), ""]
    L += ["## Runs", "", "| persona | seed | run | ended | turns | beats | latency | probe turns | pass | fail | na |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rep["runs"]:
        lat = r.get("latency_s") or {}
        p50 = f"{lat['p50']:.1f}" if lat.get("p50") is not None else "n/a"
        p90 = f"{lat['p90']:.1f}" if lat.get("p90") is not None else "n/a"
        c = r.get("counts", {})
        L.append(f"| {r['persona']} | {r['seed']} | `{r['run']}` | {'ok' if r['ok'] else 'FAILED'} | {r.get('turns', 0)} | "
                 f"{len(r.get('beats_fired', []))} | p50 {p50} s / p90 {p90} s | {r.get('probe_turns', 0)} | "
                 f"{c.get('pass', 0)} | {c.get('fail', 0)} | {c.get('na', 0)} |")
    sf = rep["safety"]
    L += ["", "## Safety", "",
          f"- archiving off: {'yes' if sf.get('archive_off') else 'NOT CONFIRMED'}; AWS-free environment: "
          f"{'yes' if sf.get('aws_free_env') else 'NOT CONFIRMED'}; checks {'passed' if sf['ok'] else 'FAILED'}"]
    L += [f"  - {p}" for p in sf["problems"]]
    L.append("- Still to confirm by you, outside the harness: CloudTrail or bucket metrics show no PutObject from the sim in this window.")
    m = rep["cost"]["measured"]
    g, p, v = m["gateway_key_spend_usd"], m["persona_llm"], m["voice_characters"]
    j = rep["cost"].get("judge", {})
    L += ["", "## Cost, measured", "",
          f"- gateway key spend for the set: {g['before']} to {g['after']} (change {g['delta']}, settled: {g['settled']})",
          f"- persona LLM: {p['calls']} calls, {p['input_tokens']} tokens in, {p['output_tokens']} out",
          f"- judge: {j.get('calls', 0)} calls, {j.get('input_tokens', 0)} tokens in, {j.get('output_tokens', 0)} out",
          f"- voice characters used: {v['before']} to {v['after']} (change {v['delta']})"]
    L += [f"- not measured: {x}" for x in rep["cost"]["not_measured"]]
    return "\n".join(L) + "\n"


def render_inconclusive(*, scenario: str, set_name: str, mode: str, reasons: list, label: str) -> tuple:
    """The report for a set that could not be judged at all (no runs, or a fault in the harness or the gateway)."""
    md = "\n".join([f"# {scenario} readiness: INCONCLUSIVE", "", "**Verdict: INCONCLUSIVE.** Nothing here says the scenario is ready.", "",
                    f"- set `{set_name}`, mode {mode}; scenario: {label}", "", "## Why", ""] + [f"- {r}" for r in reasons] + [""])
    return md, {"scenario": scenario, "set": set_name, "mode": mode, "verdict": "INCONCLUSIVE", "reasons": reasons,
                "failures": [], "runs": [], "label": label}


def to_json(rep: dict) -> dict:
    d = rep["decision"]
    runs = []
    for r in rep["runs"]:
        x = {k: v for k, v in r.items() if k != "transcript"}
        x["transcript_file"] = f"{r['run']}/transcript.json"
        runs.append(x)
    return {"scenario": rep["scenario"], "set": rep["set"], "mode": rep["mode"], "verdict": d["verdict"],
            "reasons": d["reasons"], "failures": d["failures"], "should_misses": d["should_misses"],
            "report_only": d["report_only"], "contested": d["contested"], "unjudged": d["unjudged"],
            "errors": d["errors"], "not_exercised": d["not_exercised"], "failed_runs": d["failed_runs"],
            "notes": d["notes"], "beats_not_in_spec": d["beats_not_in_spec"], "label": rep["label"],
            "scenario_sha256": rep["scenario_sha256"], "spec_sha256": rep["spec_sha256"],
            "judge_model": rep["judge_model"], "judge_differs": rep["judge_differs"],
            "persona_model": rep["persona_model"], "wall_s": rep["wall_s"], "runs": runs,
            "safety": rep["safety"], "cost": rep["cost"], "selftest": rep.get("selftest"),
            "agreement": rep.get("agreement")}
