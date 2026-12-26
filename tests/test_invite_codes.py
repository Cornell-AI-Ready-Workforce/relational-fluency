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
