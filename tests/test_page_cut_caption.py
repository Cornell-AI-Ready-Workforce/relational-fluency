"""Issue #320: a character's bubble with a name and a time and no words in it.

S3A s_1795556906_a13cd3 on production (build 5954833, 2026-11-24): Jordan's
turn showed a name and a timestamp and no text, at 01:42 and again at 05:43.
The record had the words both times. Both were silence-probe lines the
participant cut off almost at once: Jordan began at 01:40.8 and was cut 1.0 s
in, and began at 05:19.1 and was cut 0.1 s in.

The page reveals a line's caption in step with its audio, in tickSpeech, which
runs on requestAnimationFrame: only while the browser paints the page. On a
barge-in (assistant_interrupted) stopScheduledAudio froze the caption at
`turn.shown`, what the last frame had drawn. With no frame between the start
of the line's audio and the cut (a tab in the background, a covered window, a
cut inside one frame) that is nothing, and the next frame added the bubble,
empty, stamped with its own time: 05:43 for a voice that began at 05:19.

The same replay found a second way in, with the page in front: a line queued
behind the one being cut never plays, and drew an empty bubble when the clock
reached the start it had been given.

Now a cut line is frozen where a frame drawn at that instant would have put
it, a line that was never reached is dropped, and a line that ends with no
words has no bubble. These drive the page's own handleServerFrame and
playPcmChunk in the shared thin browser; "painted" advances the virtual clock
so animation frames run, "unpainted" moves the audio clock alone.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
V2 = ROOT / "static" / "v2.html"

S1 = ("Three weeks ago I stopped doing the second pass on everyone's reviews, "
      "and there's nothing in that to discuss.")
S2 = "What do you need me to do?"

PAGE_HARNESS = r"""'use strict';
const path = require('path');
const { bootV2, vm } = require(path.join(__dirname, 'stub.js'));
const PAGE = process.argv[2];
const S1 = process.argv[3], S2 = process.argv[4];

function page() {
  const b = bootV2(PAGE, '?scenario=X');
  const run = (code) => vm.runInContext(code, b.ctx);
  const frame = (m) => b.ctx.handleServerFrame({ data: JSON.stringify(m) });
  run(`
    __now = 0; __sent = [];
    audioCtx = {
      get currentTime() { return __now; },
      sampleRate: 16000, baseLatency: 0.005, outputLatency: 0.02,
      state: 'running', destination: {},
      createBuffer(ch, len, rate) {
        return { duration: len / rate, length: len, sampleRate: rate,
                 copyToChannel() {}, getChannelData: () => new Float32Array(len) };
      },
      createBufferSource() {
        return { buffer: null, connect() {}, start(t) { this.at = t; }, stop() {}, onended: null };
      },
      close() {}, addEventListener() {},
    };
    playDest = { stream: {} };
    playEl = { pause() {}, srcObject: {}, paused: false, currentTime: 1 };
    playElUsable = true; playbackChecked = true;
    playbackTime = 0; started = true;
    ws = { readyState: 1, send(m) { __sent.push(JSON.parse(m)); }, close() {} };
  `);
  const tr = b.dom.$('transcript');
  frame({ type: 'session', session_id: 's_1', scenario: { title: 'T', mode: 'group' },
          cast: [{ id: 'jordan', name: 'Jordan' }, { id: 'alex', name: 'Alex' },
                 { id: 'casey', name: 'Casey' }] });
  const p = {
    b, frame,
    // The audio clock moves and the browser paints: tickSpeech is on
    // requestAnimationFrame, which the thin browser runs off its clock.
    painted: async (t) => { run(`__now = ${t}`); await b.clock.advance(50); },
    // The audio clock moves and nothing is painted: a tab in the background.
    unpainted: (t) => { run(`__now = ${t}`); },
    // A line as the server sends it: announced, its words, its voice (secs of
    // audio, relayed in a burst), and its end unless it is still coming.
    line(id, name, seq, secs, text, more) {
      frame({ type: 'assistant_started', agent_id: id, agent_name: name, turn: seq });
      if (text) frame({ type: 'assistant_text_delta', agent_id: id, text: text });
      run(`for (let i = 0; i < ${Math.round(secs * 10)}; i++) playPcmChunk(new Int16Array(1600).buffer);`);
      if (!more) frame({ type: 'assistant_done', agent_id: id });
    },
    cut: () => frame({ type: 'assistant_interrupted' }),
    bubbles: () => tr.children.filter(c => /class="speaker/.test(c.innerHTML || ''))
      .map(c => [c.innerHTML.match(/>([^<]+):<\/span>/)[1], c.querySelector('.text').textContent]),
    acks: () => JSON.parse(run('JSON.stringify(__sent)')).filter(m => m.type === 'playback')
      .map(m => [m.turn, m.phase, !!m.interrupted]),
    queued: () => run('speechQueue.length'),
  };
  return p;
}

(async () => {
  const out = {};

  // Jordan at 01:40.8: 4.8 s of voice, cut 1.0 s in, no frame drawn since it began.
  {
    const p = page();
    p.line('jordan', 'Jordan', 1, 4.8, S1 + ' ' + S2 + ' ', true);     // plays 0.02 .. 4.82
    p.unpainted(1.0);
    p.cut();
    out.cut_unpainted = { at_the_cut: p.bubbles() };
    await p.painted(1.1); await p.painted(6.0);
    out.cut_unpainted.after = p.bubbles();
    out.cut_unpainted.queued = p.queued();
  }

  // Jordan at 05:19.1: 1.6 s of voice, cut inside its first frame.
  {
    const p = page();
    p.line('jordan', 'Jordan', 1, 1.6, "That doesn't fix it. ", true);  // plays 0.02 .. 1.62
    p.unpainted(0.08);
    p.cut();
    await p.painted(0.2); await p.painted(3.0);
    out.cut_in_first_frame = { after: p.bubbles(), queued: p.queued() };
  }

  // The same cut with the page in front: what it has always shown.
  {
    const p = page();
    p.line('jordan', 'Jordan', 1, 4.8, S1 + ' ' + S2 + ' ', true);
    await p.painted(0.5); await p.painted(1.0);
    p.cut();
    await p.painted(1.1); await p.painted(6.0);
    p.line('casey', 'Casey', 2, 2, 'One thing. Then another. ');        // plays 6.02 .. 8.02
    await p.painted(7.0); await p.painted(8.5);
    out.cut_painted = { after: p.bubbles(), queued: p.queued() };
  }

  // A line that had played out, unpainted, when the cut came: all of it was heard.
  {
    const p = page();
    p.line('alex', 'Alex', 1, 2, 'Forty open reviews. Nadia left eleven with me. ');   // 0.02 .. 2.02
    p.unpainted(3.0);
    p.cut();
    await p.painted(3.1);
    out.finished_unpainted = { after: p.bubbles(), acks: p.acks() };
  }

  // Two lines back to back, the second scheduled behind the first, and the
  // participant cuts in under the first. The page is in front throughout.
  {
    const p = page();
    p.line('alex', 'Alex', 1, 6, 'Forty open reviews. Nadia left eleven with me. ');   // 0.02 .. 6.02
    await p.painted(0.5);
    p.line('alex', 'Alex', 2, 5, 'I have my ten plus hers. How many are you signing? '); // 6.02 .. 11.02
    await p.painted(3.0);
    p.cut();
    await p.painted(3.1); await p.painted(6.5); await p.painted(12.0);
    await p.b.clock.advance(8000);        // past the start the second line had been given
    out.queued_behind = { after: p.bubbles(), acks: p.acks(), queued: p.queued() };
  }

  // A reply that is announced and closed with no words and no voice, then an
  // ordinary line: the first has no bubble and does not hold up the queue.
  {
    const p = page();
    p.line('casey', 'Casey', 1, 0, '');
    await p.painted(0.5);
    out.nothing_said = { alone: p.bubbles() };
    p.line('alex', 'Alex', 2, 1, 'Right. ');                             // plays 0.52 .. 1.52
    await p.painted(1.0); await p.painted(2.0);
    out.nothing_said.after = p.bubbles();
    out.nothing_said.queued = p.queued();
  }

  // A voice whose words never come: the name is up with the voice, as it
  // always was, and goes when the line is over with nothing under it.
  {
    const p = page();
    p.line('jordan', 'Jordan', 1, 1, '', true);                          // plays 0.02 .. 1.02
    await p.painted(0.5);
    out.voice_without_words = { playing: p.bubbles() };
    p.frame({ type: 'assistant_done', agent_id: 'jordan' });
    await p.painted(1.3); await p.painted(1.5);
    out.voice_without_words.after = p.bubbles();
    out.voice_without_words.queued = p.queued();
  }

  // A reply being re-spoken (assistant_retry empties its bubble) and cut
  // before the second attempt is reached.
  {
    const p = page();
    p.line('jordan', 'Jordan', 1, 2, 'So are we just talking. ', true);  // plays 0.02 .. 2.02
    await p.painted(0.5);
    out.retry_then_cut = { first_attempt: p.bubbles() };
    p.frame({ type: 'assistant_retry', agent_id: 'jordan' });
    p.frame({ type: 'assistant_text_delta', agent_id: 'jordan', text: 'So are we just talking about the sprint. ' });
    p.b.ctx.playPcmChunk(new Int16Array(1600).buffer);                   // from 0.52
    p.unpainted(0.51);
    p.cut();
    await p.painted(0.6); await p.painted(3.0);
    out.retry_then_cut.after = p.bubbles();
    out.retry_then_cut.queued = p.queued();
  }

  console.log('RESULT ' + JSON.stringify(out));
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def _node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the page harness needs it")
    return node


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    """Every scenario above, replayed once through the page's own code."""
    from test_client_blockers import DOM_STUB      # the shared thin browser

    node = _node()
    tmp = tmp_path_factory.mktemp("cut_caption")
    (tmp / "stub.js").write_text(DOM_STUB, encoding="utf-8")
    harness = tmp / "harness.js"
    harness.write_text(PAGE_HARNESS, encoding="utf-8")
    proc = subprocess.run([node, str(harness), str(V2), S1, S2], capture_output=True,
                          text=True, encoding="utf-8", timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    line = [l for l in proc.stdout.splitlines() if l.startswith("RESULT ")]
    assert line, proc.stdout + proc.stderr
    return json.loads(line[-1][len("RESULT "):])


def test_a_line_cut_with_no_frame_drawn_keeps_the_sentence_it_had_reached(page):
    """Jordan at 01:40.8. On main: [["Jordan", ""]], the empty bubble."""
    got = page["cut_unpainted"]
    # Drawn at the cut itself: it does not wait for the browser to paint.
    assert got["at_the_cut"] == [["Jordan", S1]]
    assert got["after"] == [["Jordan", S1]]
    assert got["queued"] == 0


def test_a_line_cut_inside_its_first_frame_is_not_an_empty_bubble(page):
    """Jordan at 05:19.1, cut 0.1 s in. On main: [["Jordan", ""]]."""
    got = page["cut_in_first_frame"]
    assert got["after"] == [["Jordan", "That doesn't fix it."]]
    assert got["queued"] == 0


def test_with_the_page_in_front_a_cut_line_shows_what_it_always_did(page):
    """The control: unchanged from main, and the next line is whole."""
    got = page["cut_painted"]
    assert got["after"] == [["Jordan", S1], ["Casey", "One thing. Then another."]]
    assert got["queued"] == 0


def test_a_line_that_had_played_out_keeps_all_of_its_words(page):
    """Finished while nothing was painted, then the cut. On main: empty."""
    got = page["finished_unpainted"]
    assert got["after"] == [["Alex", "Forty open reviews. Nadia left eleven with me."]]
    # It ended as finished, not as interrupted: the ack is as it was.
    assert [1, "end", False] in got["acks"]


def test_a_line_queued_behind_the_cut_one_gets_no_bubble(page):
    """On main the second line, never played, drew an empty Alex bubble when
    the clock reached the start it had been given."""
    got = page["queued_behind"]
    assert got["after"] == [["Alex", "Forty open reviews. Nadia left eleven with me."]]
    assert got["queued"] == 0
    # The acks are as they were: the first line began and was cut, the second
    # ended without ever beginning, and its start is never claimed afterwards.
    assert got["acks"] == [[1, "start", False], [1, "end", True], [2, "end", True]]


def test_a_reply_with_no_words_and_no_voice_has_no_bubble(page):
    """On main: [["Casey", ""]]. And it must not hold up the queue behind it."""
    got = page["nothing_said"]
    assert got["alone"] == []
    assert got["after"] == [["Alex", "Right."]]
    assert got["queued"] == 0


def test_a_voice_whose_words_never_come_leaves_no_empty_bubble_behind(page):
    got = page["voice_without_words"]
    assert got["playing"] == [["Jordan", ""]]      # the name, in time with the voice
    assert got["after"] == []
    assert got["queued"] == 0


def test_a_retried_reply_cut_before_it_is_reached_leaves_no_empty_bubble(page):
    """assistant_retry empties the bubble for the second attempt; cut before
    that attempt plays, the bubble stayed, empty, on main."""
    got = page["retry_then_cut"]
    assert got["first_attempt"] == [["Jordan", "So are we just talking."]]
    assert got["after"] == []
    assert got["queued"] == 0


def test_the_cut_does_not_read_what_the_last_frame_drew():
    """The freeze is taken from the audio clock, in the handler itself."""
    src = V2.read_text(encoding="utf-8")
    body = src.split("function stopScheduledAudio() {", 1)[1].split("\n  }\n", 1)[0]
    assert "revealByClock(turn, now)" in body
    assert "dropEmptyBubble(turn)" in body
    tick = src.split("function tickSpeech() {", 1)[1].split("\n  }\n", 1)[0]
    assert "revealByClock(turn, t)" in tick, "the frame and the cut must share one cut"
