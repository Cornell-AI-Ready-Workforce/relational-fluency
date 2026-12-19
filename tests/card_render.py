"""Helper: what the participant page really draws for a scenario's card.

Runs the page's own introCardHtml (the card before the call) and briefingHtml (the reference panel during it) in a
Node vm, on the briefing the server really builds, and hands back the text a participant would read. Used by
test_card_sections.py. Skips where node is not installed, like the other page harnesses.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

from test_browser_compat import STUB_JS  # noqa: E402
from test_participant_intro_page import PRELUDE  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
V2 = Path(os.environ.get("RF_V2_PAGE") or (ROOT / "static" / "v2.html"))

BODY = r"""
(async () => {
  const b = boot('?scenario=X', (b) => [{ match: '/api/', fn: () => b.net.res(200, {}) }]);
  await b.clock.flush();
  const data = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
  const out = {};
  for (const [id, d] of Object.entries(data)) {
    out[id] = { card: b.ctx.introCardHtml(d), call: b.ctx.briefingHtml(d, true), goal: d.briefing.goal || '' };
  }
  fs.writeFileSync(process.argv[4], JSON.stringify(out));
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def render(briefings: dict) -> dict:
    """{id: {"card": html, "call": html, "goal": text}} for {id: briefing dict}."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the page harnesses need it")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "stub.js").write_text(STUB_JS, encoding="utf-8")
        (tmp / "harness.js").write_text(PRELUDE + BODY, encoding="utf-8")
        (tmp / "in.json").write_text(
            json.dumps({k: {"briefing": v, "intro": ""} for k, v in briefings.items()}), encoding="utf-8")
        proc = subprocess.run([node, str(tmp / "harness.js"), str(V2), str(tmp / "in.json"), str(tmp / "out.json")],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return json.loads((tmp / "out.json").read_text(encoding="utf-8"))


def blocks(markup: str) -> list:
    """The lines a participant reads, in order: one per paragraph, bullet or heading."""
    text = re.sub(r"</(p|li|h4|h2|div|section)>|<br\s*/?>", "\n", markup)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return [" ".join(line.split()) for line in text.split("\n") if line.strip()]


HEADINGS = {"Your role", "Your goal", "What you know", "What you can do", "What you can't do", "How to take part",
            "What you have", "What happens in the scenario", "The situation"}


def sentences(markup: str) -> list:
    """The sentences a participant reads, without the headings and without the example of what to say, which is
    meant to echo the situation."""
    out = []
    for b in blocks(markup):
        if b in HEADINGS:
            continue
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+", b) if s.strip()]
    return [s for s in out if '"' not in s and "for example" not in s.lower()]


def words(text: str) -> set:
    return set(re.findall(r"[a-z0-9$']+", text.lower()))


def repeats(markup: str, min_words: int = 5, overlap: float = 0.7) -> list:
    """Pairs of sentences on one screen that say nearly the same thing (the shorter one is mostly contained in
    the longer one)."""
    sents = [s for s in sentences(markup) if len(words(s)) >= min_words]
    out = []
    for i in range(len(sents)):
        for j in range(i + 1, len(sents)):
            a, b = words(sents[i]), words(sents[j])
            if len(a & b) / min(len(a), len(b)) >= overlap:
                out.append((sents[i], sents[j]))
    return out


def word_count(markup: str) -> int:
    return sum(len(b.split()) for b in blocks(markup))
