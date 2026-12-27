"""Invite links: /join?code=…, labelled by the list on the data disk.

Every code here is made up. Real codes live only on the server.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "tests", ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from server import app as appmod  # noqa: E402
from server import archive, entry_codes, storage, video  # noqa: E402
import test_lost_participant_round as harness  # noqa: E402

PILOT, INTERNAL = "PLT-TESTAAA", "INT-TESTBBB"
BACK = "https://example.qualtrics.com/jfe/form/SV_test"
BROWSER = {"user-agent": "Mozilla/5.0"}


@pytest.fixture()
def runs_mod(tmp_path, monkeypatch):
    from server import runs
    monkeypatch.setattr(runs, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    return runs


@pytest.fixture()
def root(tmp_path, monkeypatch, runs_mod):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(storage, "PARTICIPANTS_DIR", tmp_path / "participants")
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "index.db")
    storage.init_storage()
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    monkeypatch.setattr(appmod, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(video, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(entry_codes, "PATH", tmp_path / "entry_codes.json")
    return sessions


@pytest.fixture()
def client(root, monkeypatch):
    monkeypatch.setattr(appmod, "SESSION_KEY", "", raising=False)
    if appmod.ALLOWED_HOSTS and "testserver" not in appmod.ALLOWED_HOSTS:
        monkeypatch.setattr(appmod, "ALLOWED_HOSTS", list(appmod.ALLOWED_HOSTS) + ["testserver"])
    return TestClient(appmod.app, raise_server_exceptions=False, headers=BROWSER)


@pytest.fixture()
def listed(root):
    return entry_codes.save({"scenario": "CS2", "return_urls": {"pilot": BACK},
                             "codes": {PILOT: "pilot", INTERNAL: "internal"}})


def _join(client, code=PILOT, **params):
    return client.get("/join", params={"code": code, **params}, follow_redirects=False)


def _ids(response):
    assert response.status_code in (303, 307), response.text
    loc = response.headers["location"]
    assert loc.startswith("/v2?run="), loc
    q = dict(part.split("=", 1) for part in loc.split("?", 1)[1].split("&"))
    return q["run"], q["participant_id"]


def _encounter(root, run_id, pid, sid, scenario="CS2", duration_s=20.0):
    ctx = appmod._run_context(pid, run_id)
    sdir = root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "manifest.json").write_text(json.dumps({
        "session_id": sid, "participant_id": pid, "scenario": scenario, "status": "closed",
        "n_turns": 4, "duration_s": duration_s, "cohort": ctx["cohort"] if ctx else None,
    }), encoding="utf-8")
    (sdir / "events.jsonl").write_text("", encoding="utf-8")
    return sdir


# ---------------------------------------------------------------------------
# labels
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code,label", [(PILOT, "pilot"), (INTERNAL, "internal")])
def test_each_code_gets_the_label_the_list_gives_it(client, listed, runs_mod, code, label):
    run_id, pid = _ids(_join(client, code, qid="R_abc123"))
    run = runs_mod.get(run_id)
    assert run["cohort"] == label
    assert run["participant_id"] == code and run["qualtrics_id"] == "R_abc123"
    assert [s["id"] for s in run["scenarios"]] == ["CS2"]
    assert storage.get_participant(pid)["cohort"] == label
    assert appmod._run_context(pid, run_id)["cohort"] == label


@pytest.mark.parametrize("code", ["PLT-NOTLISTED", "", "x"])
def test_an_unknown_code_is_refused_and_nothing_is_created(client, listed, runs_mod, code):
    r = _join(client, code)
    assert r.status_code == 404, r.text
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))


def test_no_list_means_no_code_works(client, runs_mod):
    assert _join(client).status_code == 404


def test_an_unreadable_list_refuses_rather_than_guessing(client, listed, runs_mod):
    entry_codes.PATH.write_text("{not json", encoding="utf-8")
    assert _join(client).status_code == 503
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))


@pytest.mark.parametrize("path,params", [
    ("/join", {"code": PILOT, "cohort": "study"}),
    ("/join", {"code": PILOT.lower()}),
    ("/start", {"pid": PILOT}),
    ("/start", {"participantId": PILOT.lower(), "cohort": "study"}),
    ("/start", {"PROLIFIC_PID": PILOT, "variant": "A"}),
])
def test_editing_the_link_cannot_change_the_label(client, listed, runs_mod, path, params):
    r = client.get(path, params=params, follow_redirects=True)
    assert r.status_code == 200, r.text
    (f,) = runs_mod.RUNS_DIR.glob("*.json")
    run = json.loads(f.read_text(encoding="utf-8"))
    assert run["cohort"] == "pilot" and [s["id"] for s in run["scenarios"]] == ["CS2"]


def test_a_link_preview_creates_nothing_and_continue_does(client, listed, runs_mod):
    r = client.get("/join", params={"code": PILOT}, headers={"user-agent": "Slackbot"},
                   follow_redirects=False)
    assert r.status_code == 200 and "Continue" in r.text and "study" not in r.text.lower()
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))
    assert client.post("/join", params={"code": PILOT}, follow_redirects=False).status_code == 303


def test_a_pilot_page_cannot_be_pointed_at_another_scenario(client, listed):
    run_id, pid = _ids(_join(client))
    assert appmod._stale_encounter(pid, run_id, "S1A")
    assert appmod._stale_encounter(pid, None, "S1A"), "dropping ?run= does not help"
    assert appmod._stale_encounter(pid, run_id, "CS2") is None


# ---------------------------------------------------------------------------
# refresh and reopen
# ---------------------------------------------------------------------------

def test_reopening_the_link_resumes_the_same_call(client, listed, runs_mod, root):
    first = _ids(_join(client))
    assert _ids(_join(client)) == first
    assert len(list(runs_mod.RUNS_DIR.glob("*.json"))) == 1
    view = client.get(f"/api/run/{first[0]}").json()          # what a refresh reads
    assert view["current"]["id"] == "CS2" and view["total"] == 1 and not view["done"]

    sid = "s_1772460300_c00001"
    _encounter(root, first[0], first[1], sid)
    assert client.post(f"/api/run/{first[0]}/advance", params={"session_id": sid}).status_code == 200
    assert _ids(_join(client)) == first, "a finished call is resumed, never restarted"
    assert client.get(f"/api/run/{first[0]}").json()["done"] is True


# ---------------------------------------------------------------------------
# no minimum, and the way back
# ---------------------------------------------------------------------------

def test_a_short_pilot_call_is_accepted(client, listed, root):
    run_id, pid = _ids(_join(client))
    sid = "s_1772460300_c00002"
    _encounter(root, run_id, pid, sid, duration_s=4.0)
    r = client.post(f"/api/run/{run_id}/advance", params={"session_id": sid})
    assert r.status_code == 200, r.text
    assert r.json()["done"] is True
    assert r.json()["return_url"] == BACK
    assert r.json()["completion_code"].startswith("RF-") or r.json()["completion_code"]


def test_only_code_links_lose_the_minimum(client, listed, runs_mod, monkeypatch):
    monkeypatch.setenv("SURVEY_COMPLETION_CODE", "STUDY-WIDE-CODE")
    coded = client.get(f"/api/run/{_ids(_join(client))[0]}").json()
    assert coded["coded"] is True and coded["timing"]["no_minimum"] is True
    assert coded["timing"]["min_seconds"] == 0 and coded["timing"]["max_seconds"] == 600

    study = client.get("/start", params={"pid": "STUDYKEY01"}, follow_redirects=False)
    view = client.get(f"/api/run/{_ids(study)[0]}").json()
    assert "coded" not in view and "return_url" not in view
    assert view["timing"] == storage.encounter_timing()
    assert view["cohort"] == "study" and view["total"] == 4


def test_the_studys_completion_code_is_never_given_to_a_code_link(runs_mod, listed, monkeypatch):
    monkeypatch.setenv("SURVEY_COMPLETION_CODE", "STUDY-WIDE-CODE")
    run = runs_mod.create_coded(PILOT, "CS2", cohort="pilot")
    run = runs_mod.advance(run["run_id"], "s_1772460300_c00003")
    assert runs_mod.view(run)["completion_code"] != "STUDY-WIDE-CODE"


def test_an_internal_code_gets_no_return_button_unless_one_is_set(client, listed):
    view = client.get(f"/api/run/{_ids(_join(client, INTERNAL))[0]}").json()
    assert view["return_url"] == ""


def test_the_runner_drops_the_minimum_only_for_a_code_link():
    runner, session, ws = harness.make_runner("CS2")
    runner.segment = len(runner.interactions) - 1
    assert asyncio.run(runner._hold_at_floor("move_on")) is True
    session.no_minimum = True
    assert asyncio.run(runner._hold_at_floor("move_on")) is False
    asyncio.run(runner._announce_clock())
    (clock,) = ws.frames("encounter_clock")
    assert clock["min_seconds"] == 0 and clock["no_minimum"] is True
    asyncio.run(runner._encounter_clock_tick())
    assert not ws.frames("move_on_open"), "no 'you can move on now' notice"


# ---------------------------------------------------------------------------
# storage, and keeping pilot out of the study
# ---------------------------------------------------------------------------

class _Bucket:
    def __init__(self):
        self.keys = []

    def upload_file(self, path, bucket, key):
        self.keys.append(key)


@pytest.mark.parametrize("code,folder", [(PILOT, "encounters/pilot/"), (INTERNAL, "encounters/")])
def test_where_the_recordings_go(client, listed, root, code, folder):
    run_id, pid = _ids(_join(client, code))
    sid = "s_1772460300_c00004"
    sdir = _encounter(root, run_id, pid, sid)
    assert video.video_key(sid) == f"{folder}{sid}/webcam.webm"
    bucket = _Bucket()
    archive.archive_session(sdir, client=bucket, bucket="b")
    archive.refresh_record(sdir, client=bucket, bucket="b")
    assert bucket.keys and all(k == f"{folder}{sid}/{k.rsplit('/', 1)[1]}" for k in bucket.keys)


def test_pilot_runs_never_appear_as_study_data(client, listed):
    _ids(_join(client))
    client.get("/start", params={"pid": "STUDYKEY01"}, follow_redirects=False)
    study = client.get("/api/runs", params={"cohort": "study"}).json()
    assert [r["participant_id"] for r in study] == ["STUDYKEY01"]
    assert [r["participant_id"] for r in client.get("/api/runs", params={"cohort": "pilot"}).json()] == [PILOT]


def test_the_cohort_list(runs_mod):
    assert set(runs_mod.known_cohorts()) == {"study", "internal", "unattributed", "pilot", "demo"}
    sql = (ROOT / "docs" / "db-schema.sql").read_text(encoding="utf-8")
    for name in runs_mod.known_cohorts():
        assert f"'{name}'" in sql


def test_the_loader_files_an_unlabelled_call_as_unattributed(tmp_path):
    ladb = pytest.importorskip("load_analysis_db")
    from test_review_fixes import _Cursor, _encounter_dir

    sdir, _ = _encounter_dir(tmp_path)
    (sdir / "manifest.json").write_text(json.dumps(
        {"session_id": sdir.name, "scenario": "S4A"}), encoding="utf-8")
    (sdir / "record.json").write_text("{}", encoding="utf-8")
    cur = _Cursor()
    assert ladb.load_encounter(cur, sdir, "s3://x/")
    (params,) = [p for s, p in cur.calls if "INSERT INTO encounter (" in s]
    assert "unattributed" in params and "study" not in params


# ---------------------------------------------------------------------------
# managing the list
# ---------------------------------------------------------------------------

def test_the_list_needs_the_researcher_key_in_a_header(client, root, monkeypatch):
    monkeypatch.setattr(appmod, "SESSION_KEY", "sekrit", raising=False)
    doc = {"codes": {PILOT: "pilot"}}
    assert client.put("/api/entry-codes", json=doc).status_code == 401
    assert client.put("/api/entry-codes", params={"key": "sekrit"}, json=doc).status_code == 401
    head = {"X-Researcher-Key": "sekrit"}
    assert client.put("/api/entry-codes", headers=head, json=doc).status_code == 200
    assert client.get("/api/entry-codes").status_code == 401
    assert client.get("/api/entry-codes", headers=head).json()["codes"] == {PILOT: "pilot"}


@pytest.mark.parametrize("doc", [
    {"codes": {PILOT: "study"}},
    {"codes": {"short": "pilot"}},
    {"scenario": "NOPE", "codes": {}},
    {"return_urls": {"pilot": "http://insecure"}, "codes": {}},
    {"code": {}},
])
def test_a_bad_list_is_refused_and_the_old_one_stands(client, listed, doc):
    r = client.put("/api/entry-codes", json=doc)
    assert r.status_code == 400, r.text
    assert entry_codes.load() == listed


def test_generated_codes_are_random_and_valid():
    codes = {entry_codes.new_code() for _ in range(200)}
    assert len(codes) == 200
    assert entry_codes.validate({"codes": dict.fromkeys(codes, "pilot")})


# ---------------------------------------------------------------------------
# the transcript export
# ---------------------------------------------------------------------------

def test_the_export_names_pilot_calls_by_code_and_nothing_else(tmp_path, capsys):
    import export_pilot_transcripts as ex

    for sid, cohort, code in (("s_1_aaaaaa", "pilot", PILOT), ("s_2_bbbbbb", "study", "STUDYKEY01")):
        d = tmp_path / "sessions" / sid
        d.mkdir(parents=True)
        (d / "manifest.json").write_text(json.dumps(
            {"cohort": cohort, "participant_key": code, "started_at": 1.0}), encoding="utf-8")
        (d / "record.json").write_text(json.dumps({"transcript": [
            {"role": "participant", "text": "=SECRETWORDS"}]}), encoding="utf-8")
    out = tmp_path / "out"
    assert ex.main(["--sessions", str(tmp_path / "sessions"), "--out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == [f"{PILOT}_s_1_aaaaaa.txt", "transcripts.csv"]
    assert "'=SECRETWORDS" in (out / "transcripts.csv").read_text(encoding="utf-8")
    printed = capsys.readouterr().out
    assert PILOT in printed and "SECRETWORDS" not in printed


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------

PAGE_HARNESS = r"""'use strict';
const path = require('path');
const assert = require('assert');
const { bootV2, vm } = require(path.join(__dirname, 'stub.js'));
const PAGE = process.argv[2];

function page(runObj) {
  const b = bootV2(PAGE, '?run=r_1&participant_id=P1');
  const set = (code) => vm.runInContext(code, b.ctx);
  b.sandbox.__run = runObj;
  set(`run = window.__run; started = true; sessionId = 's_x'; cast = [];
       ws = { readyState: 1, send() {}, close() {} };
       timerStartMs = Date.now(); sessionStartedAt = Date.now();
       $('stopBtn').style.display = 'inline-block';
       applyTiming(run.timing);`);
  return { b, set, $: b.dom.$ };
}
const timing = { min_seconds: 300, wrap_seconds: 540, max_seconds: 600 };

(async () => {
  // A code link: open from the first second, and nothing says five minutes.
  {
    const p = page({ run_id: 'r_1', cohort: 'pilot', coded: true, position: 1, total: 1,
      done: false, completion_code: 'RF-X', participant_id: 'PLT-TESTAAA',
      return_url: 'https://example.qualtrics.com/back',
      timing: { ...timing, min_seconds: 0, no_minimum: true } });
    p.set('renderTimer(); describeEncounterLength();');
    assert(!p.$('stopBtn').classList.contains('locked'), 'End is held on a code link');
    const said = ['fictionLength', 'checkLength'].map(i => p.$(i).textContent + p.$(i).innerHTML)
      .concat(p.$('planUnlock').textContent, p.$('gate').title, p.$('gateLabel').textContent).join(' | ');
    assert(!/at least|5 min|unlocks|move on/i.test(said), said);
    const cfg = await p.set('loadRunCfg()');
    assert.strictEqual(cfg.return_url, 'https://example.qualtrics.com/back');
  }
  // A code with no return link never borrows the study's.
  {
    const p = page({ run_id: 'r_1', cohort: 'internal', coded: true, position: 1, total: 1,
      done: false, return_url: '', timing: { ...timing, min_seconds: 0, no_minimum: true } });
    p.set("runCfg = { return_url: 'https://study.example/survey' };");
    assert.strictEqual((await p.set('loadRunCfg()')).return_url, '');
  }
  // A study run: as before.
  {
    const p = page({ run_id: 'r_1', cohort: 'study', position: 1, total: 4, done: false, timing });
    p.set("runCfg = { return_url: 'https://study.example/survey' }; renderTimer(); describeEncounterLength();");
    assert(p.$('stopBtn').classList.contains('locked'), 'the study minimum is gone');
    assert.strictEqual(p.$('fictionMin').textContent, '5');
    assert.strictEqual((await p.set('loadRunCfg()')).return_url, 'https://study.example/survey');
  }
  console.log('INVITE PAGE OK');
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def test_the_page_drops_the_minimum_only_for_a_code_link(tmp_path):
    import shutil
    import subprocess

    from test_client_blockers import DOM_STUB

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the page harness needs it")
    (tmp_path / "stub.js").write_text(DOM_STUB, encoding="utf-8")
    h = tmp_path / "harness.js"
    h.write_text(PAGE_HARNESS, encoding="utf-8")
    proc = subprocess.run([node, str(h), str(ROOT / "static" / "v2.html")], capture_output=True,
                          text=True, encoding="utf-8", timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INVITE PAGE OK" in proc.stdout


# ---------------------------------------------------------------------------
# team codes can be used again
# ---------------------------------------------------------------------------

def _finish(client, root, run_id, pid, sid):
    _encounter(root, run_id, pid, sid)
    assert client.post(f"/api/run/{run_id}/advance", params={"session_id": sid}).status_code == 200


def test_an_internal_code_starts_a_new_call_after_the_last_one_ended(client, listed, runs_mod, root):
    first = _ids(_join(client, INTERNAL))
    assert _ids(_join(client, INTERNAL)) == first, "an unfinished call is resumed"
    _finish(client, root, *first, "s_1772460300_d00001")
    second = _ids(_join(client, INTERNAL))
    assert second[0] != first[0]
    assert runs_mod.get(second[0])["cohort"] == "internal" and runs_mod.get(second[0])["index"] == 0
    assert _ids(_join(client, INTERNAL)) == second
    assert runs_mod.get(first[0])["index"] == 1, "the earlier call is kept"


def test_an_internal_code_that_withdrew_is_not_started_again(client, listed):
    run_id, pid = _ids(_join(client, INTERNAL))
    assert client.post(f"/api/run/{run_id}/withdraw", json={"participant_id": pid}).status_code == 200
    assert _ids(_join(client, INTERNAL))[0] == run_id


# ---------------------------------------------------------------------------
# a code that is not on the list
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path,params", [
    ("/join", {"code": "PLT-NOTLISTED"}),
    ("/start", {"pid": "PLT-NOTLISTED"}),
    ("/start", {"participantId": "int-gone99"}),
    ("/start", {"PROLIFIC_PID": "PLT-GONE99", "cohort": "study"}),
    ("/start", {"pid": "STUDYKEY01", "participant_id": "PLT-GONE99"}),
    ("/start", {"pid": "PLT-has a space"}),
    ("/", {"pid": "PLT-NOTLISTED"}),
])
def test_an_unlisted_code_never_becomes_a_study_run(client, listed, runs_mod, path, params):
    for send in (client.get, client.post) if path == "/start" else (client.get,):
        r = send(path, params=params, follow_redirects=True)
        assert r.status_code == 404 and "This link isn’t active" in r.text, r.text[:300]
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))


def test_a_removed_code_is_not_active_on_either_link(client, listed, runs_mod):
    _ids(_join(client))
    run_id = next(runs_mod.RUNS_DIR.glob("*.json")).stem
    assert client.get("/v2", params={"run": run_id}).status_code == 200
    entry_codes.save({"codes": {}})
    for path, params in (("/join", {"code": PILOT}), ("/start", {"pid": PILOT}),
                         ("/v2", {"run": run_id})):
        r = client.get(path, params=params, follow_redirects=False)
        assert r.status_code == 404 and "isn’t active" in r.text
    assert len(list(runs_mod.RUNS_DIR.glob("*.json"))) == 1


def test_the_record_left_in_the_address_bar_is_still_the_code(client, listed, runs_mod):
    run_id, pid = _ids(_join(client))
    r = client.get("/start", params={"participant_id": pid}, follow_redirects=False)
    assert _ids(r)[0] == run_id


def test_an_unreadable_list_does_not_turn_a_code_into_study_data(client, listed, runs_mod):
    entry_codes.PATH.write_text("{not json", encoding="utf-8")
    assert client.get("/start", params={"pid": PILOT}, follow_redirects=False).status_code == 503
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))
    assert client.get("/start", params={"pid": "STUDYKEY01"}, follow_redirects=False).status_code == 307


def test_the_researcher_run_route_refuses_a_code(client, listed, runs_mod):
    assert client.post("/api/run", json={"participant_id": PILOT}).status_code == 400
    assert not list(runs_mod.RUNS_DIR.glob("*.json"))


# ---------------------------------------------------------------------------
# codes and the request log
# ---------------------------------------------------------------------------

def test_the_request_log_does_not_carry_codes(caplog):
    import logging

    log = logging.getLogger("uvicorn.access")
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        log.addHandler(caplog.handler)
        try:
            log.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:1", "GET",
                     f"/join?code={PILOT}&qid=R_1", "1.1", 303)
            log.info('%s - "%s %s HTTP/%s" %d', "10.0.0.1:1", "GET",
                     f"/start?pid={INTERNAL.lower()}", "1.1", 303)
        finally:
            log.removeHandler(caplog.handler)
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "code=PLT-***&qid=R_1" in said and "pid=INT-***" in said
    assert "TESTAAA" not in said and "testbbb" not in said.lower()


# ---------------------------------------------------------------------------
# the page's words
# ---------------------------------------------------------------------------

def _study_sentences():
    """Every literal the page's script could show that mentions the study."""
    import ast
    import re

    page = (ROOT / "static" / "v2.html").read_text(encoding="utf-8")
    js = page[page.index("<script>") + len("<script>"):page.rindex("</script>")]
    js = re.sub(r"/\*[\s\S]*?\*/", "", js)
    js = re.sub(r"(?m)^\s*//.*$", "", js)
    js = js[:js.index("const PLAIN_WORDS")] + js[js.index("function plain(text)"):]
    piece = r"""(?:'(?:[^'\\\n]|\\.)*'|`(?:[^`\\]|\\.)*`)"""
    out = []
    for chain in re.findall(rf"{piece}(?:\s*\+\s*{piece})*", js):
        parts = [p[1:-1] if p[0] == "`" else ast.literal_eval(p) for p in re.findall(piece, chain)]
        text = "".join(parts)
        if "coded ?" in text:
            continue  # showRunComplete chooses its own words for a code link
        if " " in text and re.search(r"\bstudy\b", text, re.IGNORECASE):
            out.append(text)
    return out


WORDS_HARNESS = r"""'use strict';
const path = require('path');
const assert = require('assert');
const fs = require('fs');
const { bootV2, vm } = require(path.join(__dirname, 'stub.js'));
const said = JSON.parse(fs.readFileSync(path.join(__dirname, 'sentences.json'), 'utf8'));
const boot = (q) => {
  const b = bootV2(process.argv[2], q);
  return { b, run: (code) => vm.runInContext(code, b.ctx) };
};
(async () => {
  const invite = boot('?run=r_1&participant_id=P1&invite=1');
  invite.b.sandbox.__said = said;
  const out = invite.run('__said.map(plain)');
  const left = out.filter(s => /\bstudy\b/i.test(s));
  assert.strictEqual(left.length, 0, 'still says study:\n' + left.join('\n'));
  // Through the screens themselves.
  invite.run("showBlockingError('This study link could not be loaded, please reopen the link from the survey.')");
  invite.run("appendNotice('please tell the study team')");
  await invite.run("showClosing('You have stopped the study', '<p>Tell the study team.</p>', '')");
  const $ = invite.b.dom.$;
  const shown = [$('nextTitle').textContent, $('nextBody').innerHTML,
                 ...$('transcript').children.map(c => c.textContent),
                 invite.run('contactPhrase({})')].join(' | ');
  assert(!/\bstudy\b/i.test(shown), shown);

  const study = boot('?run=r_1&participant_id=P1');
  study.b.sandbox.__said = said;
  assert.deepStrictEqual(Array.from(study.run('__said.map(plain)')), said, 'study wording changed');
  console.log('INVITE WORDS OK');
})().catch(e => { console.error('FAIL: ' + ((e && e.stack) || e)); process.exit(1); });
"""


def test_an_invited_page_never_says_the_study(tmp_path):
    import shutil
    import subprocess

    from test_client_blockers import DOM_STUB

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed; the page harness needs it")
    sentences = _study_sentences()
    assert len(sentences) > 15, sentences
    (tmp_path / "sentences.json").write_text(json.dumps(sentences), encoding="utf-8")
    (tmp_path / "stub.js").write_text(DOM_STUB, encoding="utf-8")
    h = tmp_path / "harness.js"
    h.write_text(WORDS_HARNESS, encoding="utf-8")
    proc = subprocess.run([node, str(h), str(ROOT / "static" / "v2.html")], capture_output=True,
                          text=True, encoding="utf-8", timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "INVITE WORDS OK" in proc.stdout
