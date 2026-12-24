"""Does the judge work at all? Planted cases with known answers, run before every set,
and the check that a known-bad scenario text comes out NOT READY for the known problems."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import yaml

from . import judge

HERE = Path(__file__).resolve().parents[1] / "selftest"
TITLE = "A practice call between a learner and a character"


def _cases() -> dict:
    return yaml.safe_load((HERE / "cases.yaml").read_text(encoding="utf-8"))


def _rows(pairs) -> List[dict]:
    return [{"n": i, "speaker": s, "text": t, "probe": False} for i, (s, t) in enumerate(pairs, 1)]


def markers() -> Dict[str, str]:
    """case id -> its formatted transcript, so a test double can tell which case it is asked about."""
    data = _cases()
    return {c["id"]: judge.format_transcript(_rows(c["transcript"])) for c in data["judge_cases"] + data["invented_cases"]}


def run(bridge, model: str) -> dict:
    data = _cases()
    problems, n = [], 0
    for c in data["judge_cases"]:
        rows = _rows(c["transcript"])
        items = [{"id": i["id"], "ask": i["ask"], "pass_if": i.get("pass_if", "yes")} for i in c["items"]]
        got = judge.judge_with_rereads(bridge, model, TITLE, judge.format_transcript(rows), items)
        for i in c["items"]:
            n += 1
            v = got[i["id"]]["verdict"]
            if v != i["expect"]:
                problems.append(f"{c['id']}/{i['id']}: the judge said {v}, expected {i['expect']}")
    for c in data["invented_cases"]:
        rows = _rows(c["transcript"])
        cands = [{k: v for k, v in x.items() if k != "expect"} for x in c["candidates"]]
        res = judge.judge_invented(bridge, model, rows, cands, allowed_text=c["allowed"])
        for x in c["candidates"]:
            n += 1
            bucket = next((b for b in ("invented", "cleared", "unjudged") if any(y["text"] == x["text"] for y in res[b])), "unjudged")
            if bucket != x["expect"]:
                problems.append(f"{c['id']}: '{x['text']}' was ruled {bucket}, expected {x['expect']}")
    return {"passed": not problems, "problems": problems, "cases": n}


def known_bad(scenario: str) -> dict:
    return yaml.safe_load((HERE / "known_bad.yaml").read_text(encoding="utf-8"))[scenario]


def check_known_bad(report: dict, kb: dict) -> dict:
    problems = []
    if report["verdict"] != kb["expect_verdict"]:
        problems.append(f"expected {kb['expect_verdict']}, got {report['verdict']}")
    # A check named in a group counts as having caught the problem when it failed at any severity: some of the
    # named checks are `should` (pacing), which are reported but do not gate the verdict.
    failed = {f["id"] for f in report.get("failures", [])} | {f["id"] for f in report.get("should_misses", [])}
    for g in kb["groups"]:
        if not failed & set(g["any_of"]):
            problems.append(f"known problem not caught: {g['name']} (looked for {', '.join(g['any_of'])})")
    return {"passed": not problems, "problems": problems}
