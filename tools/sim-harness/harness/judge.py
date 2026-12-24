"""The LLM judge.

One structured call per run for all of a persona's `llm` expectations; the judge
answers each question YES or NO (or NA) as asked, and the harness maps that to
pass or fail with the entry's `pass_if`, so the model never has to reason about
which way round an expectation is written. It never sees the persona, the
severity, or whether a pass was hoped for.

Any failure (or NA) is re-read twice, blind: a separate call per re-read, one
question only, worded differently, with no sight of the first answer. The three
votes decide by majority; a split is shown as contested.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from typing import Dict, Iterable, List, Optional, Tuple

PREFERRED = ["nto.gemini-3.6-flash", "nto.gemini-3.7-flash", "nto.gemini-3.8-flash", "nto.gemini-3.5-flash",
             "nto.gemini-2.5-pro", "nto.gemini-2.5-flash", "nto.gemini-4-carbon", "nto.gemini-4-hydrogen"]
ALLOWED_CAP = 24000
DEFAULT_MAX_TOKENS = 2500

SYSTEM = (
    "You are a careful reviewer of practice phone calls. A learner practises a workplace skill by "
    "speaking to a character played by software. You are shown one call, as numbered turns, and a "
    "list of questions about it. Answer each question YES or NO from the text alone. Answer NA only "
    "if the call gives no basis at all. Do not give the benefit of the doubt: if the text does not "
    "show it, the answer is NO. Quote nothing that is not in the call.\n\n"
    "Reply with JSON only, in exactly this shape:\n"
    '{"results": [{"id": "<question id>", "answer": "yes|no|na", "turns": [<turn numbers relied on>], '
    '"reason": "<one short sentence>"}]}\n'
    "Answer every question once, using its id."
)


def select_model(available: Iterable[str], *, avoid: Iterable[str] = (), fallback: Optional[str] = None,
                 preferences: Iterable[str] = PREFERRED) -> Tuple[Optional[str], bool]:
    """(model, differs_from_the_characters_and_persona). Falls back to `fallback`
    (the same model, with this judge-only prompt) when nothing else is offered."""
    avail, avoid = list(available), set(avoid)
    for m in list(preferences) + sorted(avail):
        if m in avail and m not in avoid:
            return m, True
    return fallback, False


def format_transcript(rows: List[dict]) -> str:
    out = []
    for r in rows:
        who = "Learner" if r["speaker"] == "learner" else str(r["speaker"]).capitalize()
        out.append(f"{r['n']}. {who}: {r['text']}")
    return "\n".join(out)


def cap_allowed(text: str) -> str:
    return text if len(text) <= ALLOWED_CAP else text[:ALLOWED_CAP]


def build_prompt(title: str, material: str, items: List[dict]) -> Tuple[str, str]:
    qs = "\n".join(f"[{i['id']}] {i['ask']}" for i in items)
    return SYSTEM, f"{title}:\n\n{material}\n\nQUESTIONS\n{qs}"


def _extract_json(raw: str) -> Optional[dict]:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    try:
        return json.loads(text)
    except ValueError:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except ValueError:
            return None
    return None


def parse_answers(raw: str) -> Dict[str, dict]:
    data = _extract_json(raw)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return {}
    out = {}
    for r in data["results"]:
        if isinstance(r, dict) and r.get("id"):
            out[str(r["id"])] = {"answer": str(r.get("answer", "")).strip().lower(),
                                 "turns": [t for t in (r.get("turns") or []) if isinstance(t, int)],
                                 "reason": str(r.get("reason", ""))[:240]}
    return out


def to_verdict(answer: str, pass_if: str = "yes") -> str:
    a, want = (answer or "").lower(), (pass_if or "yes").lower()
    if a not in ("yes", "no"):
        return "na"
    return "pass" if a == want else "fail"


def _complete(bridge, model: str, system: str, user: str, max_tokens: int) -> str:
    """One call; an empty reply (a thinking model that ran out of room) is retried once with double."""
    for tokens in (max_tokens, max_tokens * 2):
        r = bridge.call("complete", model=model, system=system, max_tokens=tokens,
                        messages=[{"role": "user", "content": user}])
        if (r.get("text") or "").strip():
            return r["text"]
    return ""


BATCH = 4


def _unjudged(why: str) -> dict:
    return {"verdict": "unjudged", "answer": "", "turns": [], "reason": why}


def _judge_chunk(bridge, model, title, material, items, max_tokens) -> Dict[str, dict]:
    """One call for these questions (twice if the reply cannot be read); still unreadable: split in half, so one
    long answer cannot take every question down with it."""
    system, user = build_prompt(title, material, items)
    answers: Dict[str, dict] = {}
    for _ in range(2):
        answers = parse_answers(_complete(bridge, model, system, user, max_tokens))
        if answers:
            break
    if not answers:
        if len(items) == 1:
            return {items[0]["id"]: _unjudged("the judge's reply could not be read")}
        mid = len(items) // 2
        return {**_judge_chunk(bridge, model, title, material, items[:mid], max_tokens),
                **_judge_chunk(bridge, model, title, material, items[mid:], max_tokens)}
    out = {}
    for it in items:
        a = answers.get(it["id"])
        if a is None:
            out[it["id"]] = {"verdict": "na", "answer": "", "turns": [], "reason": "the judge did not answer this question"}
        else:
            out[it["id"]] = {**a, "verdict": to_verdict(a["answer"], it.get("pass_if", "yes"))}
    return out


def judge_items(bridge, model: str, title: str, material: str, items: List[dict], *,
                max_tokens: int = DEFAULT_MAX_TOKENS) -> Dict[str, dict]:
    """{id: {verdict, answer, turns, reason}} for every item, asked BATCH questions at a time."""
    out: Dict[str, dict] = {}
    for i in range(0, len(items), BATCH):
        out.update(_judge_chunk(bridge, model, title, material, items[i:i + BATCH], max_tokens))
    return out


REREAD_FRAMES = [
    "Here is {title}. Read it slowly. First find the turns that bear on the question, then answer it.\n\n{material}\n\nQUESTION\n[{id}] {ask}",
    "Check the question below against the call turn by turn, looking for the strongest evidence for the opposite answer to the one that comes to mind first, and only then answer.\n\n{title}:\n\n{material}\n\nQUESTION\n[{id}] {ask}",
]


def _reread(bridge, model, title, material, item, variant, max_tokens) -> dict:
    user = REREAD_FRAMES[variant].format(title=title, material=material, id=item["id"], ask=item["ask"])
    got = parse_answers(_complete(bridge, model, SYSTEM, user, max_tokens)).get(item["id"])
    if not got:
        return {"verdict": "na", "answer": "", "turns": [], "reason": "no readable answer"}
    return {**got, "verdict": to_verdict(got["answer"], item.get("pass_if", "yes"))}


ALWAYS_REREAD = ("must", "never")


def agreement(votes: List[str]) -> tuple:
    """(votes for the top answer, number of votes): (3, 3) is unanimous, (2, 3) is a split."""
    return Counter(votes).most_common(1)[0][1], len(votes)


def judge_with_rereads(bridge, model: str, title: str, material: str, items: List[dict], *,
                       max_tokens: int = DEFAULT_MAX_TOKENS) -> Dict[str, dict]:
    """judge_items, then two more blind reads (different wording, one question each) of every `must` or `never`
    question whatever the first read said, and of anything else that failed or was NA. The majority of the
    three votes decides; a split is marked contested. An item with no `severity` is treated as `should`."""
    first = judge_items(bridge, model, title, material, items, max_tokens=max_tokens)
    by_id = {i["id"]: i for i in items}
    out = {}
    for iid, res in first.items():
        votes = [res["verdict"]]
        reasons = [res.get("reason", "")]
        turns = list(res.get("turns", []))
        if res["verdict"] != "unjudged" and (res["verdict"] in ("fail", "na") or
                                             by_id[iid].get("severity") in ALWAYS_REREAD):
            for v in (0, 1):
                rr = _reread(bridge, model, title, material, by_id[iid], v, max_tokens)
                votes.append(rr["verdict"])
                reasons.append(rr.get("reason", ""))
                turns += [t for t in rr.get("turns", []) if t not in turns]
        counts = Counter(votes)
        top, n = counts.most_common(1)[0]
        final = top if n > len(votes) / 2 else ("na" if len(votes) > 1 else top)
        out[iid] = {**res, "verdict": final, "votes": votes, "contested": len(set(votes)) > 1,
                    "turns": sorted(set(turns)), "reasons": reasons}
    return out


def judge_invented(bridge, model: str, transcript: List[dict], candidates: List[dict], *, allowed_text: str,
                   max_tokens: int = DEFAULT_MAX_TOKENS) -> dict:
    """Rule on the deterministic candidates. A candidate is 'invented' when it is a
    fact (name, amount, id, time, place) that is neither in the scenario's allowed
    facts nor something the learner said earlier."""
    if not candidates:
        return {"invented": [], "cleared": [], "unjudged": []}
    items = [{"id": f"cand{i}", "pass_if": "no",
              "ask": (f'In turn {c["n"]} the character said "{c["excerpt"]}". Is "{c["text"]}" a fact that the '
                      f"character made up, meaning it is neither in the ALLOWED FACTS below nor something the learner "
                      f"said earlier in the call? Answer YES only if it was made up.")}
             for i, c in enumerate(candidates, 1)]
    material = format_transcript(transcript) + "\n\nALLOWED FACTS (from the scenario):\n" + cap_allowed(allowed_text)
    res = judge_with_rereads(bridge, model, "A practice call and the facts the scenario allows", material, items,
                             max_tokens=max_tokens)
    out = {"invented": [], "cleared": [], "unjudged": []}
    for i, c in enumerate(candidates, 1):
        r = res[f"cand{i}"]
        bucket = {"fail": "invented", "pass": "cleared"}.get(r["verdict"], "unjudged")
        out[bucket].append({**c, "votes": r.get("votes"), "contested": r.get("contested"), "reason": r.get("reason")})
    return out
