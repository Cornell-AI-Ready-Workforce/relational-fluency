"""What the last screens tell a participant about the survey and their code.

PR #36 added a line to the stop/decline/fault card, the branch shown when no
return link is configured (production today):

    '<p>You must return to the Qualtrics survey now and enter the code
     <b class="code">${RF-COMPLETE}</b> ...'

Inside a single-quoted string ``${...}`` is not substituted, so the page
printed the characters "${RF-COMPLETE}" as the code. It was also the wrong
card: finishing the run goes through showRunComplete, and showClosing is the
exit that, since 2026-09-23, hands out no code. The real code is per run
(server/runs.py completion_code, "RF-" + 8 hex).

These tests paint both cards with the page's own functions, the way the other
page harnesses do, against the production config (no return_url).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from test_client_blockers import V2, _run  # noqa: E402


CLOSING_HARNESS = r"""'use strict';
const assert = require('assert');
const { bootV2, vm } = require('./stub.js');

const PAGE = process.argv[2];
const set = (b, code) => vm.runInContext(code, b.ctx);
const $ = (b, id) => b.dom.document.getElementById(id);
const vis = (el) => el.style.display && el.style.display !== 'none';

const RUN = { done: true, position: 5, total: 4, completed: [1, 2, 3, 4], run_id: 'r_1',
              completion_code: 'RF-AB12CD34', participant_id: 'p_test', current: null };

// Production: /api/run/config has no return_url, so there is no button and
// the text is the only thing sending them back.
function booted() {
  const b = bootV2(PAGE, '?run=r_1');
  b.net.route([
    { match: '/api/run/config', fn: () => b.net.res(200, {
        return_url: '', return_label: 'Return to the survey', contact_name: '', contact_email: '' }) },
  ]);
  set(b, 'run = ' + JSON.stringify(RUN) + ';');
  return b;
}

(async () => {
  // --- finishing: the real code, and where to take it --------------------
  {
    const b = booted();
    b.ctx.showRunComplete();
    await b.clock.advance(500);
    const body = $(b, 'nextBody').innerHTML;
    assert(/RF-AB12CD34/.test(body), 'the finished screen does not show the run\'s code: ' + body);
    assert(/Qualtrics survey/.test(body), 'the finished screen does not send them back to Qualtrics: ' + body);
    assert(!/\$\{/.test(body), 'an unfilled placeholder reached the page: ' + body);
    assert(!vis($(b, 'nextBtn')), 'a return button with no return link');
  }

  // --- stopping between encounters: no code, still the way back ----------
  {
    const b = booted();
    b.ctx.showClosing('Finishing here', '<p>bye</p>', '');
    await b.clock.advance(500);
    const body = $(b, 'nextBody').innerHTML;
    assert(!/\$\{/.test(body), 'an unfilled placeholder reached the page: ' + body);
    assert(!/enter the code|RF-/.test(body), 'the no-code exit told them to enter a code: ' + body);
    assert(/Qualtrics survey/.test(body), 'the closing card does not send them back to Qualtrics: ' + body);
  }

  // --- withdrawing mid-run: the partial code the run really has ----------
  {
    const b = booted();
    b.ctx.showClosing('You have stopped the study', '<p>bye</p>', 'RF-PARTIAL-0A1B2C3D');
    await b.clock.advance(500);
    const body = $(b, 'nextBody').innerHTML;
    assert(/RF-PARTIAL-0A1B2C3D/.test(body), 'the partial code is missing: ' + body);
    assert(!/\$\{/.test(body), 'an unfilled placeholder reached the page: ' + body);
  }

  console.log('CLOSING OK');
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def test_the_last_screens_show_the_real_code_and_send_them_to_qualtrics(tmp_path):
    assert "CLOSING OK" in _run(tmp_path, CLOSING_HARNESS, V2)


RETURN_HARNESS = r"""'use strict';
const assert = require('assert');
const { bootV2, vm } = require('./stub.js');

const PAGE = process.argv[2];
const set = (b, code) => vm.runInContext(code, b.ctx);
const $ = (b, id) => b.dom.document.getElementById(id);
const vis = (el) => el.style.display && el.style.display !== 'none';

const RUN = { done: true, position: 5, total: 4, completed: [1, 2, 3, 4], run_id: 'r_1',
              completion_code: 'RF-AB12CD34', participant_id: 'p_test', current: null };
const SURVEY = 'https://survey.invalid/jfe/form/SV_x';
// An upload that is still running, as the last encounter's usually is here.
const UPLOADING = "liveUpload = { settled: false, sid: 's_1772460300_44c9a2', promise: new Promise(() => {}) };";

// A finished run with the survey link configured. `open` decides what
// window.open does: 'tab' opens one, 'blocked' returns null, and 'none' leaves
// the browser with no window.open at all.
async function finished(open, returnUrl) {
  const b = bootV2(PAGE, '?run=r_1');
  let gone = null;
  b.sandbox.location = { search: '?run=r_1', get href() { return ''; },
                         set href(v) { gone = v; }, reload() {} };
  const opened = [];
  if (open !== 'none') {
    b.sandbox.window.open = (url, target) => {
      const tab = open === 'tab' ? { opener: b.sandbox.window } : null;
      opened.push({ url: String(url), target, tab });
      return tab;
    };
  }
  b.net.route([
    { match: '/api/run/config', fn: () => b.net.res(200, {
        return_url: returnUrl || SURVEY, return_label: 'Return to the survey',
        contact_name: '', contact_email: '' }) },
  ]);
  set(b, 'run = ' + JSON.stringify(RUN) + ';');
  b.ctx.showRunComplete();
  await b.clock.advance(500);
  return { b, opened, gone: () => gone };
}

(async () => {
  // --- the card: the code, the button, and what the button will do --------
  {
    const { b } = await finished('tab');
    const body = $(b, 'nextBody').innerHTML;
    assert(/RF-AB12CD34/.test(body), 'the finished screen lost the code: ' + body);
    assert(vis($(b, 'nextBtn')), 'a survey link is configured and there is no button');
    assert.strictEqual($(b, 'nextBtn').textContent, 'Return to the survey');
    assert(/opens the survey in a new tab/.test(body), 'the card does not say where the button goes: ' + body);
    assert(/This page stays open/.test(body), 'the card does not say the code stays: ' + body);
    assert(!/\$\{/.test(body), 'an unfilled placeholder reached the page: ' + body);
  }

  // --- pressing it opens the survey beside this page, which stays ---------
  {
    const { b, opened, gone } = await finished('tab');
    $(b, 'nextBtn').onclick();
    await b.clock.advance(100);
    assert.strictEqual(opened.length, 1, 'the survey was not opened');
    assert.strictEqual(opened[0].target, '_blank', 'the survey replaced this page: ' + opened[0].target);
    const url = opened[0].url;
    assert(url.startsWith(SURVEY + '?'), 'not the configured survey: ' + url);
    assert(/[?&]run=r_1(&|$)/.test(url), 'the survey cannot tell which run this is: ' + url);
    assert(/[?&]code=RF-AB12CD34(&|$)/.test(url), 'the code did not go with them: ' + url);
    assert(/[?&]pid=p_test(&|$)/.test(url), 'the survey cannot tell who this is: ' + url);
    assert.strictEqual(opened[0].tab.opener, null, 'the survey tab kept a handle on this page');
    assert.strictEqual(gone(), null, 'this page left, and took the code with it: ' + gone());
    assert(/RF-AB12CD34/.test($(b, 'nextBody').innerHTML), 'the code went off the screen');
    assert.strictEqual($(b, 'nextBtn').textContent, 'Return to the survey');
    // A second press is a second chance, not a dead button.
    $(b, 'nextBtn').onclick();
    assert.strictEqual(opened.length, 2, 'the button worked once only');
  }

  // --- a recording still being saved is left alone ------------------------
  // The page does not leave, so there is nothing to hold and nothing lost.
  {
    const { b, opened, gone } = await finished('tab');
    set(b, UPLOADING);
    $(b, 'nextBtn').onclick();
    await b.clock.advance(20000);
    assert.strictEqual(opened.length, 1, 'the survey was not opened');
    assert.strictEqual(gone(), null, 'the page left under a running upload: ' + gone());
    assert(!/press again/.test($(b, 'nextBtn').textContent),
      'the button held them for an upload that nothing was cutting off: ' + $(b, 'nextBtn').textContent);
    assert.strictEqual(b.beacons.length, 0,
      'an upload that is still running was reported abandoned: ' + JSON.stringify(b.beacons));
  }

  // --- a survey link that already has a query keeps it --------------------
  {
    const { b, opened } = await finished('tab', SURVEY + '?Q_Language=EN');
    $(b, 'nextBtn').onclick();
    assert(opened[0].url.startsWith(SURVEY + '?Q_Language=EN&run=r_1&'),
      'the link\'s own query was mangled: ' + opened[0].url);
  }

  // --- a browser that opens no tab: this page goes there, as before -------
  for (const open of ['blocked', 'none']) {
    const { b, opened, gone } = await finished(open);
    $(b, 'nextBtn').onclick();
    await b.clock.advance(10);
    assert.strictEqual(opened.filter(o => o.tab).length, 0);
    assert(gone() && gone().startsWith(SURVEY + '?') && /[?&]code=RF-AB12CD34(&|$)/.test(gone()),
      open + ': a button that did nothing: ' + gone());
  }

  // --- ...and then the exit is held for the upload, with a way through ----
  {
    const { b, gone } = await finished('blocked');
    set(b, UPLOADING);
    $(b, 'nextBtn').onclick();
    await b.clock.advance(100);
    assert.strictEqual(gone(), null, 'the exit did not wait at all for the recording');
    assert(/press again to leave now/.test($(b, 'nextBtn').textContent), 'no immediate escape offered');
    await b.clock.advance(13000);
    assert(gone() && gone().startsWith(SURVEY + '?'), 'the hold never released: ' + gone());
    assert(b.beacons.length === 1 && /client_error=abandoned/.test(b.beacons[0]),
      'a recording lost on the way out left no record: ' + JSON.stringify(b.beacons));
  }

  console.log('RETURN OK');
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def test_the_return_button_opens_the_survey_beside_the_code(tmp_path):
    """With a survey link configured, the finished card's button opens the
    survey in a new tab and the card stays: the survey asks for the code in a
    box, and until 2026-11-28 the button replaced the page that showed it
    (and cut off the last recording's upload, behind a hold). A browser that
    opens no tab still gets the old exit."""
    assert "RETURN OK" in _run(tmp_path, RETURN_HARNESS, V2)


def test_no_html_fragment_in_a_plain_string_carries_a_placeholder():
    """``'<p>...${x}...</p>'`` prints "${x}" verbatim; only a backtick
    template fills it. Checked over the whole participant page, not only the
    closing cards, because this is an easy slip anywhere HTML is concatenated."""
    src = V2.read_text(encoding="utf-8")
    bad = [src.count("\n", 0, m.start()) + 1
           for m in re.finditer(r"'<[^'\n`]*\$\{[^'\n`]*'", src)]
    assert not bad, f"static/v2.html lines {bad}: ${{...}} inside a single-quoted string"
