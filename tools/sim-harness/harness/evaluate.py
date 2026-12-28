"""Evaluate one run (or the card) against a spec: deterministic checks first, then
all the `llm` questions in one judge call, then the invented-facts candidates."""
from __future__ import annotations

from typing import List, Optional

from . import checks, judge, participant

STATUS = {True: "pass", False: "fail", None: "na"}
TITLE_CALL = "A practice call between a learner and a character"
TITLE_CARD = "The card a learner reads before a practice call"


def _row(e: dict, persona: str, seed, run: str, **kw) -> dict:
    return {"id": e["id"], "kind": e.get("kind", "det"), "severity": e.get("severity", "should"),
            "report_only": bool(e.get("report_only")), "persona": persona, "seed": seed, "run": run,
            "status": "na", "findings": [], "contested": False, "votes": None, "turns": [], "reason": "",
            "ask": e.get("ask"), "check": e.get("check"), **kw}


def _items(llm: List[dict]) -> List[dict]:
    """The judge's question list. `allow: [...]` names facts the scenario itself supplies, so a question about
    'new' people or numbers does not count them."""
    out = []
    for e in llm:
        ask = e["ask"]
        if e.get("allow"):
            ask += " These do not count as new, they are part of the scenario: " + ", ".join(e["allow"]) + "."
        out.append({"id": e["id"], "ask": ask, "pass_if": e.get("pass_if", "yes"), "severity": e.get("severity", "should")})
    return out


def _llm_rows(bridge, model, items, entries, title, material, persona, seed, run) -> List[dict]:
    rows = []
    try:
        res = judge.judge_with_rereads(bridge, model, title, material, items)
    except Exception as exc:  # noqa: BLE001, a gateway failure must not read as a pass
        res = {i["id"]: {"verdict": "unjudged", "reason": f"judge call failed: {type(exc).__name__}: {exc}"} for i in items}
    for e in entries:
        r = res[e["id"]]
        rows.append(_row(e, persona, seed, run, status=r["verdict"], contested=bool(r.get("contested")),
                         votes=r.get("votes"), turns=r.get("turns", []), reason=(r.get("reason") or ""),
                         reasons=r.get("reasons")))
    return rows


def _det_row(e, ctx, persona, seed, run):
    try:
        out = checks.run_check(e, ctx)
    except checks.UnknownCheck:
        return _row(e, persona, seed, run, status="error",
                    findings=[{"n": None, "excerpt": f"the spec names check '{e['check']}' which is not implemented"}]), None
    except TypeError as exc:
        return _row(e, persona, seed, run, status="error",
                    findings=[{"n": None, "excerpt": f"check '{e['check']}' was given bad parameters: {exc}"}]), None
    return _row(e, persona, seed, run, status=STATUS[out["passed"]], findings=out["findings"]), out


def evaluate_rows(spec: dict, persona: str, *, seed, run: str, bridge, model: str, transcript: List[dict],
                  events: List[dict], view: Optional[dict], records: List[dict], error_frames: List[str],
                  latencies: List[float], scenario_text: str) -> List[dict]:
    exps = list(spec.get("global", [])) + list((spec.get("personas", {}).get(persona) or {}).get("expect", []))
    ctx = checks.Context(transcript=transcript, events=events, view=view, records=records,
                         error_frames=error_frames, latencies=latencies, scenario_text=scenario_text)
    rows, pending_invented = [], []
    for e in exps:
        if e.get("kind") == "llm":
            continue
        row, out = _det_row(e, ctx, persona, seed, run)
        if out is not None and e.get("check") == "invented_facts":
            row["candidates"] = out.get("candidates", [])
            if out["passed"] is None and out.get("candidates"):
                pending_invented.append(row)
        rows.append(row)
    llm = [e for e in exps if e.get("kind") == "llm"]
    rows += _llm_rows(bridge, model, _items(llm),
                      llm, TITLE_CALL, judge.format_transcript(transcript), persona, seed, run) if llm else []
    for row in pending_invented:
        try:
            res = judge.judge_invented(bridge, model, transcript, row["candidates"], allowed_text=scenario_text)
        except Exception as exc:  # noqa: BLE001
            row.update(status="unjudged", reason=f"judge call failed: {type(exc).__name__}: {exc}")
            continue
        if res["invented"]:
            row.update(status="fail", findings=row["findings"] + res["invented"],
                       contested=any(c.get("contested") for c in res["invented"]))
        elif res["unjudged"]:
            row.update(status="unjudged", reason="a candidate fact could not be ruled on")
        else:
            row.update(status="pass", reason=f"{len(res['cleared'])} candidate fact(s) checked and cleared")
    return rows


def evaluate_card(spec: dict, view: dict, *, bridge, model: str) -> List[dict]:
    exps = spec.get("card", [])
    ctx = checks.Context(view=view)
    rows = []
    for e in exps:
        if e.get("kind") != "llm":
            rows.append(_det_row(e, ctx, "card", None, "card")[0])
    llm = [e for e in exps if e.get("kind") == "llm"]
    if llm:
        rows += _llm_rows(bridge, model, _items(llm),
                          llm, TITLE_CARD, participant.view_text(view), "card", None, "card")
    return rows
