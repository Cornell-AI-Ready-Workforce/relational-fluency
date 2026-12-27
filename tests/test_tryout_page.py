"""The public tryout page: off by default, and its pictures all exist."""
import re
from pathlib import Path

from fastapi.testclient import TestClient

from server.app import app

from test_participant_intro_page import _run

ROOT = Path(__file__).resolve().parents[1]


def test_the_page_is_off_unless_switched_on(monkeypatch):
    client = TestClient(app, base_url="http://127.0.0.1")
    monkeypatch.delenv("TRYOUT_ENABLED", raising=False)
    assert client.get("/tryout").status_code == 404
    assert client.get("/static/tryout.html").status_code == 404
    monkeypatch.setenv("TRYOUT_ENABLED", "1")
    assert client.get("/tryout").status_code == 200


def test_every_picture_the_page_names_is_there():
    page = (ROOT / "server" / "tryout.html").read_text(encoding="utf-8")
    named = {f"tryout/{n}" for n in re.findall(r"img\('([\w-]+\.(?:webp|png))'", page)}
    named |= {f"tryout/{n}.webp" for n in re.findall(r"over\('([\w-]+)'\)", page)}
    named |= {f"tryout/{n}-back.webp" for n in re.findall(r"back\('(\w+)'\)", page)}
    named |= set(re.findall(r'href="/static/(tryout/[\w-]+\.png)"', page))
    assert len(named) > 24, sorted(named)
    assert not [n for n in named if not (ROOT / "static" / n).is_file()]


# ---------- the participant page, at the demo address and at its own ----------

BOOT = r"""
  const at = (pathname, search) => boot(search, (b) => [
    { match: '/api/scenarios/', fn: () => b.net.res(200, BRIEF) },
    { match: '/api/participant', fn: () => b.net.res(200, { participant_id: 'p_new' }) },
    { match: '/api/run/config', fn: () => b.net.res(200, {
        return_url: 'https://survey.example/back', contact_name: 'A Researcher' }) },
    { match: '/api/', fn: () => b.net.res(404, {}) },
  ], { extra: { location: { search, pathname, href: 'http://t' + pathname + search,
                            host: 't', protocol: 'http:', reload() {}, replace() {} } } });
  const click = async (b, id) => { b.dom.$(id).click(); await b.clock.flush(); };
  const through = async (b) => {
    await b.clock.flush(); await click(b, 'fictionAck'); await click(b, 'audioCheckSkip');
  };
"""


def test_a_demo_call_creates_no_record_and_offers_no_survey(tmp_path):
    _run(tmp_path, BOOT + r"""
  const b = at('/tryout/call', '?scenario=S4A&participant_id=p_1&run=r_1&key=k&invite=1');
  await through(b);
  // Nothing in the address but the scenario is read, and nothing is written.
  assert.strictEqual(b.net.calls.filter(c => c.method !== 'GET').length, 0);
  assert(!b.net.calls.some(c => /p_1|r_1|key=/.test(c.url)), JSON.stringify(b.net.calls));
  assert.strictEqual(b.ctx.plain('the study team'), 'the team');
  assert(!/study|survey/i.test(b.ctx.contactPhrase({ contact_name: 'A Researcher' })));
  assert.strictEqual((await b.ctx.loadRunCfg()).return_url, '');
  b.ctx.showDirectEndCard();
  assert.strictEqual(b.dom.$('nextBtn').textContent, 'Back to the tryout page');
  assert(/Nothing from it was saved/.test(b.dom.$('nextBody').innerHTML));
""", "DEMO")


def test_the_participant_page_is_as_it_was(tmp_path):
    _run(tmp_path, BOOT + r"""
  const b = at('/v2', '?scenario=S4A');
  await through(b);
  assert.strictEqual(posts(b, '/api/participant').length, 1);
  assert.strictEqual(b.ctx.plain('the study team'), 'the study team');
  assert(/A Researcher/.test(b.ctx.contactPhrase({ contact_name: 'A Researcher' })));
  assert.strictEqual((await b.ctx.loadRunCfg()).return_url, 'https://survey.example/back');
  b.ctx.showDirectEndCard();
  assert.strictEqual(b.dom.$('nextBtn').textContent, 'Close');
""", "STUDY")
