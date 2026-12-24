"""The never / must / should rules, and the set's verdict.

never   one failure in any run fails the set.
must    has to hold in at least ceil(2/3) of the runs of its persona that exercised it.
should  reported, never changes the verdict. Rows marked report_only are listed apart.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import List, Optional

UNSET = object()


def _group(rows):
    g = defaultdict(list)
    for r in rows:
        g[(r["persona"], r["id"])].append(r)
    return g


def decide(runs: List[dict], *, card_rows: List[dict], safety_problems: List[str], selftest_passed=UNSET,
           spec_hash: Optional[str] = None, scenario_hash: Optional[str] = None,
           beats_in_scenario: Optional[List[str]] = None, beats_in_spec: Optional[List[str]] = None) -> dict:
    ok_runs = [r for r in runs if r.get("ok")]
    failed_runs = [{"persona": r["persona"], "seed": r["seed"], "run": r["run"], "problems": r.get("problems", [])}
                   for r in runs if not r.get("ok")]
    rows = [x for r in ok_runs for x in r["rows"]] + list(card_rows)
    counted = [x for x in rows if not x.get("report_only")]
    failures, not_exercised = [], []
    for (persona, rid), grp in _group(counted).items():
        sev = grp[0]["severity"]
        if sev == "never":
            failures += [{**x, "why": "a 'never' check failed"} for x in grp if x["status"] == "fail"]
        elif sev == "must":
            applicable = [x for x in grp if x["status"] in ("pass", "fail")]
            if not applicable:
                if grp[0]["status"] != "unjudged" and all(x["status"] == "na" for x in grp):
                    not_exercised.append(grp[0])
                continue
            need = math.ceil(2 * len(applicable) / 3)
            holds = sum(1 for x in applicable if x["status"] == "pass")
            if holds < need:
                why = f"a 'must' held in {holds} of {len(applicable)} run(s); it needs {need}"
                failures += [{**x, "why": why} for x in applicable if x["status"] == "fail"]
    gating = [x for x in counted if x["severity"] in ("never", "must")]
    unjudged = [x for x in gating if x["status"] == "unjudged"]
    errors = [x for x in counted if x["status"] == "error"]
    should_misses = [x for x in counted if x["severity"] == "should" and x["status"] == "fail"]
    report_only = [x for x in rows if x.get("report_only") and x["status"] == "fail"]
    contested = [x for x in counted if x.get("contested")]

    notes, reasons = [], []
    if selftest_passed is None:
        notes.append("The judge self-test has not been run for this set, so the verdict is not independently trusted.")
    if spec_hash and scenario_hash and spec_hash != scenario_hash:
        notes.append(f"The spec is older than the scenario (reviewed against {spec_hash[:8]}, the scenario is now {scenario_hash[:8]}).")
    elif not spec_hash and scenario_hash:
        notes.append("The spec is not tied to a scenario version (no reviewed_scenario_sha256).")

    if safety_problems:
        verdict = "INCONCLUSIVE"
        reasons = [f"safety: {p}" for p in safety_problems] + ["a failed safety check voids the whole set"]
    elif failures:
        verdict = "NOT READY"
    elif selftest_passed is False:
        verdict, reasons = "INCONCLUSIVE", ["the judge self-test failed, so no verdict can be trusted"]
    elif failed_runs or unjudged or errors:
        verdict = "INCONCLUSIVE"
        if failed_runs:
            reasons.append(f"{len(failed_runs)} run(s) did not complete and must be re-run")
        if unjudged:
            reasons.append(f"{len(unjudged)} 'never'/'must' result(s) could not be judged")
        if errors:
            reasons.append(f"{len(errors)} check(s) errored (the spec names something that does not run)")
    else:
        verdict = "READY"
    return {"verdict": verdict, "reasons": reasons, "failures": failures, "should_misses": should_misses,
            "report_only": report_only, "contested": contested, "unjudged": unjudged, "errors": errors,
            "not_exercised": not_exercised, "failed_runs": failed_runs, "notes": notes,
            "beats_not_in_spec": sorted(set(beats_in_scenario or []) - set(beats_in_spec or [])) if beats_in_scenario else []}
