"""Two switches the server holds for a one-to-one character, so that the reply
model does not have to work them out from its brief: is he in, and has the
learner persuaded him.

A second model reads the conversation after each learner turn, beside the reply
and never in front of it, so a switch takes effect from the reply after the one
it happened in. Each yes must quote the learner. A switch that is on stays on,
and a check that fails changes nothing.

A scenario turns this on with `switch_check: access_then_willing`; that rule,
its prompt and its lines are the only ones so far.
"""
import json
import logging
import re

log = logging.getLogger(__name__)

RULE = "access_then_willing"
CHECK_MODEL = "nto.gemini-4-argon"

PROMPT = """You check a phone call between a LEARNER (from a finance company) and RAY (a car salesperson who cannot log in).
Turns are numbered. Decide two things using only what the LEARNER said.

added: the learner has brought in the access team (Partner Access) to add Ray to the system on this call, saying the team is adding him, will add him, or that they are contacting that team now to do it.
NOT a yes: resending an invitation; promising it will work later; asking about the team; explaining why he was missed.

tied: in the same turn as that or a later one, the learner named ONE program benefit and said what it does for Ray's buyer or for how Ray sells.
NOT a yes: a list of two or more features; explaining the automatic checks or why an application is held up; how-to steps for using the program (tap this, text that) with no word on why it helps; a vague claim ("it makes things smoother"); a promise, a guarantee, a claim about approval or a payment amount; support hours; a recap of the login.
A later list does not cancel an earlier yes.

Reply with JSON only: {"added": true|false, "added_quote": "", "added_turn": 0, "tied": true|false, "tied_quote": "", "tied_turn": 0}
Each yes needs the learner's exact words as its quote and that turn's number."""


def norm(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def request(model, turns):
    convo = "\n".join(f"{n}. {w}: {t}" for n, (w, t) in enumerate(turns, 1))
    body = {"model": model, "max_tokens": 1500, "temperature": 0,
            "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": convo}]}
    body["reasoning_effort"] = "none"
    return body


def decide(raw, turns):
    """(number of the turn that added him, number of the tying turn), None where not proven."""
    out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    learner = {n: norm(t) for n, (w, t) in enumerate(turns, 1) if w == "LEARNER"}

    def proof(name):
        q = norm(out.get(name + "_quote"))
        if out.get(name) is not True or len(q.split()) < 3:
            return None
        return next((n for n, t in learner.items() if q in t), None)

    a, t = proof("added"), proof("tied")
    return a, (t if a is not None and t is not None and t >= a else None)


LINES = {
    "locked": "NOW: you still cannot log in. Do not say you are in and do not agree to try the program. Answer them, or ask a question.",
    "in_new": "NOW: your login has just started working. Say so in this reply. You are not persuaded, so do not agree to try it; ask what it does for your buyer.",
    "in": "NOW: you are logged in but not persuaded. Do not agree to try it yet. Ask how it helps your buyer, or which one thing helps if they listed several.",
    "yes_new": "NOW: they have persuaded you. In this reply, say that you will try it with your next buyer.",
    "yes": "NOW: you have agreed to try it with your next buyer. Do not take it back.",
}
SAID_IN = re.compile(r"\b(i ?'?a?m in|i have got in|i ve got in|just got in|logged in|i can get in|we are in|i m in)\b")
SAID_YES = re.compile(r"\b(i will|i ll|i am going to|i m going to|let me) (try|use|give) (it|that|this|the)\b")


class Switches:
    def __init__(self):
        self.added = False
        self.tied = False

    def state(self, items) -> str:
        """Which of LINES the next reply is told."""
        said = [norm(i["text"]) for i in items
                if i.get("type") == "message" and i.get("role") == "assistant" and i["text"]]
        if not self.added:
            return "locked"
        if not self.tied:
            return "in" if any(SAID_IN.search(t) for t in said) else "in_new"
        return "yes" if any(SAID_YES.search(t) for t in said) else "yes_new"

    async def check(self, http, url, api_key, items):
        turns = [("LEARNER" if i["role"] == "user" else "RAY", i["text"].strip()) for i in items
                 if i.get("type") == "message" and i.get("role") in ("user", "assistant") and i["text"].strip()
                 and i["text"].strip() != "[no speech]"]
        try:
            r = await http.post(url, headers={"Authorization": f"Bearer {api_key}"},
                                json=request(CHECK_MODEL, turns))
            r.raise_for_status()
            added, tied = decide(r.json()["choices"][0]["message"]["content"], turns)
        except Exception as exc:  # noqa: BLE001 - keep the last known state
            log.warning("Switch check failed: %s", type(exc).__name__)
            return
        self.added = self.added or added is not None
        self.tied = self.tied or (self.added and tied is not None)
        log.info("Switch check: added=%s tied=%s", self.added, self.tied)
