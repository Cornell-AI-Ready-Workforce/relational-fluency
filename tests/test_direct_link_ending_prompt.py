"""Issue #315: the page contradicted the intro card about how the call ends.

CS1's card says "The call ends on its own. You don't need to end it." At the
floor the page then said "You can end this conversation whenever you are
ready, or keep talking." CS1 is not part of any run: it is reached only by a
direct link (?scenario=CS1), so the direct link's notice now matches the card.
Run links keep their move-on notice (the end policy of issue #34).
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "static" / "v2.html"

PAGE_HARNESS = r"""'use strict';
const path = require('path');
const assert = require('assert');
const { bootV2, vm } = require(path.join(__dirname, 'stub.js'));
const PAGE = process.argv[2];

// Everything the page says when the floor passes, by either route.
function atTheFloor(search, runObj, route) {
  const b = bootV2(PAGE, search);
  const run = (code) => vm.runInContext(code, b.ctx);
  b.sandbox.__run = runObj;
  run(`run = window.__run; started = true; sessionId = 's_x'; cast = [{ id: 'dale', name: 'Dale' }];
       ws = { readyState: 1, send() {}, close() {} };
       timerStartMs = Date.now(); sessionStartedAt = Date.now();`);
  if (route === 'page clock') {
    run('timerStartMs = floorStartMs = Date.now() - 301 * 1000; renderTimer();');
  } else {
    b.ctx.handleServerFrame({ data: JSON.stringify({ type: 'move_on_open' }) });
  }
  const notes = b.dom.$('transcript').children
    .filter(c => c.className === 'system-note').map(c => c.textContent);
  return { floating: b.dom.$('gateNote').textContent, notes };
}

for (const route of ['page clock', 'server frame']) {
  const direct = atTheFloor('?scenario=CS1', null, route);
  const want = "This conversation ends on its own. You don't need to end it.";
  assert.strictEqual(direct.floating, want,
    route + ': direct link says ' + JSON.stringify(direct.floating));
  assert.deepStrictEqual(direct.notes, [want], route + ': ' + JSON.stringify(direct.notes));

  // Run links are unchanged, the last conversation of a run included.
  for (const [position, words] of [
    [1, 'You can move on to the next conversation whenever you are ready, or keep talking.'],
    [4, 'You can end this conversation whenever you are ready, or keep talking.'],
  ]) {
    const r = atTheFloor('?run=r_1&participant_id=P1',
      { run_id: 'r_1', cohort: 'study', position, total: 4, done: false }, route);
    assert.deepStrictEqual(r.notes, [words], route + ' run ' + position + ': ' + JSON.stringify(r.notes));
  }
}
process.exit(0);
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_the_direct_links_notice_matches_the_card(tmp_path):
    from test_client_blockers import DOM_STUB      # the shared thin browser

    harness = tmp_path / "harness.js"
    harness.write_text(PAGE_HARNESS, encoding="utf-8")
    (tmp_path / "stub.js").write_text(DOM_STUB, encoding="utf-8")
    done = subprocess.run(["node", str(harness), str(V2)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_cs1_card_still_says_the_call_ends_on_its_own():
    card = (ROOT / "scenarios" / "v3" / "CS1_complaint_pile.yaml").read_text(encoding="utf-8")
    assert "The call ends on its own. You don't need to end it." in card
