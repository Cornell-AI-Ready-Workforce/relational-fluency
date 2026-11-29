"""The encounter clock: a five-minute floor, a nine-minute warning, a
ten-minute stop (5:00 / 9:00 / 10:00 since 2026-10-15; 7:00 / 11:00 / 12:00
before, and docs/study1-plan.md E4 still describes those).

The floor is enforced in two places and this file holds both to the same
numbers: the runner (the participant's move-on) and POST /api/run/{id}/advance,
the backstop for the page's End button. The automatic exits (the actor's end
tool, the auto-advance) are held to the stop instead; tests/test_end_policy.py
has those. Withdrawal is never gated; internal runs are exempt from the floor
at /advance.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server import app as appmod  # noqa: E402
from server import storage  # noqa: E402
import test_lost_participant_round as harness  # noqa: E402  (FakeSession / make_runner)


# ---------------------------------------------------------------------------
# the numbers
# ---------------------------------------------------------------------------

def test_the_defaults_are_the_studys_numbers(monkeypatch):
    for k in ("ENCOUNTER_MIN_SECONDS", "ENCOUNTER_WRAP_SECONDS", "ENCOUNTER_MAX_SECONDS"):
        monkeypatch.delenv(k, raising=False)
    assert storage.encounter_timing() == {"min_seconds": 300.0, "wrap_seconds": 540.0, "max_seconds": 600.0}


def test_the_environment_overrides_them(monkeypatch):
    monkeypatch.setenv("ENCOUNTER_MIN_SECONDS", "300")
    monkeypatch.setenv("ENCOUNTER_WRAP_SECONDS", "600")
    monkeypatch.setenv("ENCOUNTER_MAX_SECONDS", "660")
    assert storage.encounter_timing() == {"min_seconds": 300.0, "wrap_seconds": 600.0, "max_seconds": 660.0}


def test_an_unusable_value_falls_back_rather_than_zeroing_the_floor(monkeypatch, capsys):
    monkeypatch.setenv("ENCOUNTER_MIN_SECONDS", "seven minutes")
    assert storage.encounter_timing()["min_seconds"] == 300.0
    assert "ENCOUNTER_MIN_SECONDS" in capsys.readouterr().out


def test_the_wrap_and_stop_cannot_sit_below_the_floor(monkeypatch):
    monkeypatch.setenv("ENCOUNTER_MIN_SECONDS", "500")
    monkeypatch.setenv("ENCOUNTER_WRAP_SECONDS", "100")
    monkeypatch.setenv("ENCOUNTER_MAX_SECONDS", "200")
    t = storage.encounter_timing()
    assert t["max_seconds"] >= t["min_seconds"] and t["min_seconds"] <= t["wrap_seconds"] <= t["max_seconds"]


def test_the_run_view_carries_the_clock(tmp_path, monkeypatch):
    from server import runs
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setenv("ENCOUNTER_MIN_SECONDS", "300")
    run = runs.create("P_TIMING", qualtrics_id="R_T", cohort="internal")
    assert runs.view(run)["timing"]["min_seconds"] == 300.0


# ---------------------------------------------------------------------------
# the advance route
# ---------------------------------------------------------------------------

@pytest.fixture()
def runs_mod(tmp_path, monkeypatch):
    from server import runs
    monkeypatch.setattr(runs, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runs, "RUNS_DIR", tmp_path / "runs")
    return runs


@pytest.fixture()
def store(tmp_path, monkeypatch, runs_mod):
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(storage, "PARTICIPANTS_DIR", tmp_path / "participants")
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "index.db")
    storage.init_storage()
    return storage


@pytest.fixture()
def sessions_root(tmp_path, monkeypatch, store):
    from server import video
    root = tmp_path / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(appmod, "SESSIONS_DIR", root)
    monkeypatch.setattr(video, "SESSIONS_DIR", root)
    return root


@pytest.fixture()
def client(store, sessions_root, monkeypatch):
    monkeypatch.setattr(appmod, "SESSION_KEY", "", raising=False)
    if appmod.ALLOWED_HOSTS and "testserver" not in appmod.ALLOWED_HOSTS:
        monkeypatch.setattr(appmod, "ALLOWED_HOSTS", list(appmod.ALLOWED_HOSTS) + ["testserver"])
    return TestClient(appmod.app, raise_server_exceptions=False)


def _enrol(store, runs_mod, key, cohort="study"):
    run = runs_mod.create(key, qualtrics_id=f"R_{key}", cohort=cohort, variant="A")
    pid = store.create_participant(code=key)
    run["participant_record_id"] = pid
    runs_mod.save(run)
    return run, pid


def _encounter(sessions_root, run, pid, sid, *, started_ago=None, duration_s=None):
    sdir = sessions_root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    manifest = {"session_id": sid, "participant_id": pid,
                "scenario": run["scenarios"][0]["id"], "status": "closed", "n_turns": 6}
    if started_ago is not None:
        manifest["started_at"] = time.time() - started_ago
    if duration_s is not None:
        manifest["duration_s"] = duration_s
    (sdir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (sdir / "events.jsonl").write_text(
        json.dumps({"type": "user_transcript", "final": True, "text": "hello"}) + "\n", encoding="utf-8")
    return sdir


def test_a_study_encounter_under_the_floor_is_refused_with_a_reason(client, store, runs_mod, sessions_root):
    run, pid = _enrol(store, runs_mod, "PKEY_FLOOR")
    _encounter(sessions_root, run, pid, "s_1772460300_f10001", started_ago=100)
    r = client.post(f"/api/run/{run['run_id']}/advance", params={"session_id": "s_1772460300_f10001"})
    assert r.status_code == 409, r.text
    assert "asks for" in r.json()["detail"] and "Stop and leave" in r.json()["detail"]
    assert runs_mod.get(run["run_id"])["index"] == 0, "the run advanced anyway"


def test_an_encounter_past_the_floor_advances(client, store, runs_mod, sessions_root):
    run, pid = _enrol(store, runs_mod, "PKEY_OK")
    _encounter(sessions_root, run, pid, "s_1772460300_f10002", duration_s=431.2)
    r = client.post(f"/api/run/{run['run_id']}/advance", params={"session_id": "s_1772460300_f10002"})
    assert r.status_code == 200, r.text
    assert r.json()["position"] == 2


def test_the_closed_manifests_duration_is_what_counts_not_the_clock_now(client, store, runs_mod, sessions_root):
    """A participant who finished at 7:10 and pressed End an hour later is not
    refused, and one who finished at 3:00 is not admitted by waiting."""
    run, pid = _enrol(store, runs_mod, "PKEY_DUR")
    _encounter(sessions_root, run, pid, "s_1772460300_f10003", started_ago=3600, duration_s=180.0)
    r = client.post(f"/api/run/{run['run_id']}/advance", params={"session_id": "s_1772460300_f10003"})
    assert r.status_code == 409, r.text


def test_internal_runs_are_exempt(client, store, runs_mod, sessions_root):
    run, pid = _enrol(store, runs_mod, "PKEY_INT", cohort="internal")
    _encounter(sessions_root, run, pid, "s_1772460300_f10004", started_ago=30)
    r = client.post(f"/api/run/{run['run_id']}/advance", params={"session_id": "s_1772460300_f10004"})
    assert r.status_code == 200, r.text


def test_a_lowered_floor_is_honoured(client, store, runs_mod, sessions_root, monkeypatch):
    monkeypatch.setenv("ENCOUNTER_MIN_SECONDS", "60")
    run, pid = _enrol(store, runs_mod, "PKEY_LOW")
    _encounter(sessions_root, run, pid, "s_1772460300_f10005", duration_s=90)
    r = client.post(f"/api/run/{run['run_id']}/advance", params={"session_id": "s_1772460300_f10005"})
    assert r.status_code == 200, r.text


def test_withdrawal_is_never_gated(client, store, runs_mod, sessions_root):
    run, pid = _enrol(store, runs_mod, "PKEY_WD")
    _encounter(sessions_root, run, pid, "s_1772460300_f10006", started_ago=20)
    r = client.post(f"/api/run/{run['run_id']}/withdraw",
                    json={"participant_id": pid, "session_id": "s_1772460300_f10006"})
    assert r.status_code == 200, r.text
    assert r.json()["withdrawn"]


# ---------------------------------------------------------------------------
# the runner
# ---------------------------------------------------------------------------

def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _study_numbers(monkeypatch):
    for k in ("ENCOUNTER_MIN_SECONDS", "ENCOUNTER_WRAP_SECONDS", "ENCOUNTER_MAX_SECONDS"):
        monkeypatch.delenv(k, raising=False)


def _last_segment(runner):
    runner.segment = len(runner.interactions) - 1
    runner._series_idx = 0


def test_only_the_final_interaction_is_the_last_segment():
    runner, _, _ = harness.make_runner("S1A")      # two 1:1 interactions
    assert runner._is_last_segment() is False
    _last_segment(runner)
    assert runner._is_last_segment() is True


def test_moving_on_between_interactions_is_never_held():
    runner, session, ws = harness.make_runner("S1A")
    assert _run(runner._hold_at_floor("move_on")) is False
    assert not session.store.of("floor_held") and not ws.frames("floor_held")


def test_the_last_interaction_is_held_until_the_floor_and_says_so_once():
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    assert _run(runner._hold_at_floor("move_on")) is True
    assert _run(runner._hold_at_floor("end_conversation")) is True
    held = session.store.of("floor_held")
    assert len(held) == 1 and held[0]["reason"] == "move_on" and held[0]["seconds_left"] > 280
    assert len(ws.frames("floor_held")) == 2, "the page is told each time; the record once"


def test_past_the_floor_nothing_is_held():
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    # The floor counts from the participant's first line (pipeline
    # 2026-09-28b); here they spoke as the encounter opened.
    runner._encounter_started_at = runner._first_line_at = time.time() - 421
    assert _run(runner._hold_at_floor("move_on")) is False
    assert not session.store.of("floor_held")


def test_the_participants_move_on_does_not_complete_an_early_encounter(monkeypatch):
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    calls = []

    async def advance():
        calls.append(1)
        return False
    monkeypatch.setattr(runner, "_advance_segment", advance)
    _run(runner._handle_client_command(json.dumps({"type": "advance_interaction"})))
    assert calls == [] and not ws.frames("encounter_complete")
    assert ws.frames("floor_held")
    runner._encounter_started_at = runner._first_line_at = time.time() - 500
    _run(runner._handle_client_command(json.dumps({"type": "advance_interaction"})))
    assert calls == [1] and ws.frames("encounter_complete")


def test_the_actors_end_tool_is_held_past_the_floor_too(monkeypatch):
    """Held until the stop now, not the floor (2026-09-28): before 7:00 the
    page is still told to keep going; after it nothing more is sent."""
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    calls = []

    async def advance():
        calls.append(1)
        return False
    monkeypatch.setattr(runner, "_advance_segment", advance)
    _run(runner._advance_from_tool())
    assert calls == []
    (held,) = session.store.of("auto_end_held")
    assert held["reason"] == "end_conversation"
    assert ws.frames("floor_held"), "a goodbye before the floor is followed by 'keep going'"
    assert not session.store.of("floor_held"), "floor_held is the participant's move-on"
    runner._encounter_started_at = runner._first_line_at = time.time() - 500
    _run(runner._advance_from_tool())
    assert calls == [] and len(ws.frames("floor_held")) == 1
    runner._encounter_started_at = time.time() - 721       # past the stop
    _run(runner._advance_from_tool())
    assert calls == [1]


def test_the_actors_end_tool_does_not_finish_the_final_segment_after_the_floor(monkeypatch):
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    # Past the floor, which counts from the participant's first line (28b).
    runner._encounter_started_at = runner._first_line_at = time.time() - 500
    calls = []

    async def advance():
        calls.append(1)
        return False
    monkeypatch.setattr(runner, "_advance_segment", advance)
    _run(runner._advance_from_tool())
    assert calls == [] and not ws.frames("encounter_complete")
    assert [h["reason"] for h in session.store.of("auto_end_held")] == ["end_conversation"]
    assert not ws.frames("floor_held"), "past the floor the page already says they may move on"


def _tool_call_bridge():
    """A gpt bridge whose events are one end_conversation call, for the 1:1
    pump (_pump_events) as a live call reaches it."""
    from test_participant_turn_integrity import GPT, bridge
    rt = bridge(GPT)

    async def events():
        yield {"type": "tool_call", "name": "end_conversation",
               "call_id": "call_E1", "arguments": "{}"}
    rt.events = events
    return rt


def _outputs(rt):
    return [m["item"]["call_id"] for m in rt.ws.sent
            if m["type"] == "conversation.item.create"
            and m["item"].get("type") == "function_call_output"]


def test_the_one_to_one_actor_tool_does_not_finish_the_final_segment_after_the_floor():
    """Through the pump, not only _on_tool_call: held AND answered, so the
    character goes on. PR #61's pump held the call without answering it,
    which on gpt is the 140 s of silence of s_1790278762_09bcbb."""
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    runner._encounter_started_at = runner._first_line_at = time.time() - 500
    rt = _tool_call_bridge()
    _run(runner._pump_events(rt))
    assert not ws.frames("encounter_complete") and runner._closed is False
    assert _outputs(rt) == ["call_E1"], "the held call was not answered"
    (ans,) = session.store.of("tool_call_answered")
    assert ans["reason"] == "held_to_ceiling"
    (held,) = session.store.of("auto_end_held")
    assert held["reason"] == "end_conversation"
    assert not session.store.of("floor_held"), "floor_held is the participant's move-on"


@pytest.mark.parametrize("last", [True, False])
def test_at_the_stop_a_call_is_the_ceilings_and_nothing_reconnects(monkeypatch, last):
    """At 12:00 the call completes the encounter as the ceiling, in whichever
    interaction it comes, and the pump ends closed: returning open reads to
    _model_to_client as the gateway dropping a live encounter."""
    runner, session, ws = harness.make_runner("S1A")
    if last:
        _last_segment(runner)
    runner._encounter_started_at = time.time() - 721
    calls = []

    async def advance():
        calls.append(1)
        return True
    monkeypatch.setattr(runner, "_advance_segment", advance)
    rt = _tool_call_bridge()
    _run(runner._pump_events(rt))
    assert calls == [] and not _outputs(rt)
    (done,) = ws.frames("encounter_complete")
    assert done["reason"] == "ceiling" and len(session.store.of("ceiling_reached")) == 1
    assert runner._closed is True


def test_at_the_stop_a_move_on_is_the_ceilings(monkeypatch):
    runner, session, ws = harness.make_runner("S1A")
    runner._encounter_started_at = runner._first_line_at = time.time() - 721
    calls = []

    async def advance():
        calls.append(1)
        return True
    monkeypatch.setattr(runner, "_advance_segment", advance)
    _run(runner._handle_client_command(json.dumps({"type": "advance_interaction"})))
    assert calls == [], "moved to the next interaction past the stop"
    (done,) = ws.frames("encounter_complete")
    assert done["reason"] == "ceiling" and session.store.of("ceiling_reached")
    assert not session.store.of("advance_requested")


def test_automatic_advance_keeps_the_final_segment_open_until_the_ceiling(monkeypatch):
    runner, session, ws = harness.make_runner("S1A")
    _last_segment(runner)
    runner._encounter_started_at = runner._first_line_at = time.time() - 500
    # Past the interaction's own pacing too, or this returns before the hold.
    runner._interaction_started_at = time.time() - 400
    runner._turns_this_interaction = 20
    runner._next_trigger = lambda: None
    calls = []

    async def advance():
        calls.append(1)
        return False
    monkeypatch.setattr(runner, "_advance_segment", advance)
    _run(runner._maybe_advance())
    assert calls == [] and not ws.frames("encounter_complete")
    assert [h["reason"] for h in session.store.of("auto_end_held")] == ["auto_advance"]


def test_the_wrap_is_called_once_and_the_stop_completes_the_encounter():
    runner, session, ws = harness.make_runner("S1A")
    runner._encounter_started_at = time.time() - 560       # past 9:00, before 10:00
    assert _run(runner._at_ceiling()) is False
    assert _run(runner._at_ceiling()) is False
    assert len(session.store.of("ceiling_wrap")) == 1 and len(ws.frames("wrap_up")) == 1
    runner._encounter_started_at = time.time() - 610       # past 10:00
    assert _run(runner._at_ceiling()) is True
    assert _run(runner._at_ceiling()) is True
    done = ws.frames("encounter_complete")
    assert len(done) == 1, "a turn and the clock's tick both reach the stop; the page is told once"
    assert done[-1]["reason"] == "ceiling"
    assert session.store.of("ceiling_reached")


def test_the_stop_outranks_planted_beats_still_waiting(monkeypatch):
    runner, session, ws = harness.make_runner("S1A")
    runner._encounter_started_at = time.time() - 800
    monkeypatch.setattr(runner, "_next_trigger", lambda: {"id": "t_still_waiting"})
    _run(runner._maybe_advance())
    assert ws.frames("encounter_complete") and session.store.of("ceiling_reached")


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------

def test_the_page_takes_its_clock_from_the_run_and_holds_end_until_the_floor():
    src = (ROOT / "static" / "v2.html").read_text(encoding="utf-8")
    assert "applyTiming(run.timing)" in src
    assert "let MIN_S = 5 * 60, WRAP_S = 9 * 60, MAX_S = 10 * 60;" in src
    early = src[src.index("$('stopBtn').addEventListener('click'"):]
    # The confirm names the last conversation differently (#275), so cut at
    # the line that picks the wording.
    early = early[:early.index("const last = !run || run.position >= run.total;")]
    assert "'Finish this conversation? It is the last one.'" in src
    assert "return;" in early and "endSession()" not in early, \
        "End before the floor must not end the session; it says why and stays"
    assert "Stop and leave the study" in early, "the note names the control that is never held"
    assert "s >= MAX_S && started && !ceilingFired" in src, "the page has no hard stop of its own"
    for frame in ("'floor_held'", "'wrap_up'"):
        assert f"m.type === {frame}" in src, f"the page ignores {frame}"
    assert "/asks for/.test(detail)" in src, "a 409 from the floor is rendered as a dead end"
