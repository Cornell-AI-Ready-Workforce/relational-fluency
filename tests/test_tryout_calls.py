"""Public tryout calls: labelled demo, nothing kept, two limits, off by default.

The last test runs the real app and the real voice runner against the fake
voice services in tools/load, as two subprocesses, and then reads everything
the app wrote.
"""
import asyncio
import json
import math
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from server import app as app_module
from server import storage, tryout
from server.session import Session, registry

ROOT = Path(__file__).resolve().parents[1]
HOST = {"origin": "http://127.0.0.1", "host": "127.0.0.1"}


@pytest.fixture
def data(tmp_path, monkeypatch):
    """An empty data directory, the tryout on, and its counters at zero."""
    monkeypatch.setattr(storage, "DATA_DIR", tmp_path)
    monkeypatch.setattr(storage, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(storage, "PARTICIPANTS_DIR", tmp_path / "participants")
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "index.db")
    for name, value in (("_active", 0), ("_day", ""), ("_today", 0)):
        monkeypatch.setattr(tryout, name, value)
    monkeypatch.setenv("ARCHIVE_SESSIONS_TO_S3", "0")
    monkeypatch.setenv("TRYOUT_ENABLED", "1")
    monkeypatch.delenv("TRYOUT_MAX_CALLS", raising=False)
    monkeypatch.delenv("TRYOUT_DAILY_CALLS", raising=False)
    return tmp_path


def files(folder: Path) -> list:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


class Runner:
    """Stands in for the voice runner and writes everything a real one would."""

    seen = []
    wait = 0.0

    def __init__(self, session, ws):
        self.session, self.ws = session, ws

    async def run(self):
        Runner.seen.append(self.session)
        store = self.session.store
        store.event("user_turn", text="a secret sentence")
        store.append_user_audio(b"\x01\x00" * 1600)
        store.append_assistant_audio(b"\x01\x00" * 1600, agent_id=self.session.scenario.cast[0].id)
        self.session.append_user("a secret sentence")
        await asyncio.sleep(Runner.wait)
        await self.ws.send_json({"type": "ran"})


@pytest.fixture
def client(data, monkeypatch):
    Runner.seen, Runner.wait = [], 0.0
    monkeypatch.setattr(app_module, "RealtimeVoiceSessionRunner", Runner)
    return TestClient(app_module.app, base_url="http://127.0.0.1")


def call(client, scenario="S3A", headers=HOST):
    """Every message of one call, until the server closes it."""
    got = []
    with client.websocket_connect(f"/ws/tryout?scenario={scenario}", headers=headers) as ws:
        try:
            while True:
                got.append(ws.receive_json())
        except WebSocketDisconnect:
            return got


def test_off_means_no_page_and_no_call(client, monkeypatch):
    for value in (None, "0"):
        monkeypatch.delenv("TRYOUT_ENABLED", raising=False) if value is None \
            else monkeypatch.setenv("TRYOUT_ENABLED", value)
        for path in ("/tryout", "/tryout/call?scenario=S3A"):
            assert client.get(path).status_code == 404, path
        with pytest.raises(WebSocketDisconnect):
            call(client)
    assert Runner.seen == []


def test_only_the_four_scenarios_from_this_site(client):
    for headers, scenario in ((HOST, "CS2"), (HOST, "S1B"),
                              ({"host": "127.0.0.1"}, "S3A"),
                              ({"host": "127.0.0.1", "origin": "https://elsewhere.example"}, "S3A")):
        with pytest.raises(WebSocketDisconnect):
            call(client, scenario, headers)
    assert client.get("/tryout/call?scenario=CS2").status_code == 404
    assert Runner.seen == []


def test_the_demo_call_is_the_participant_page_itself(client):
    """One file, so a change to the app reaches the demo."""
    for scenario in tryout.SCENARIOS:
        demo = client.get(f"/tryout/call?scenario={scenario}")
        assert demo.status_code == 200
        assert demo.text == client.get(f"/v2?scenario={scenario}").text


def test_the_tryout_page_never_says_study(client):
    assert "study" not in client.get("/tryout").text.lower()


def test_the_server_labels_it_demo_and_keeps_nothing(client, data):
    got = call(client, "S1A")
    assert [m["type"] for m in got] == ["session", "ran"]
    session = Runner.seen[0]
    # The page is told exactly what a participant call is told.
    assert got[0] == app_module._session_frame(session)
    assert [a["photo"] for a in got[0]["cast"]] == [a.photo for a in session.scenario.cast]
    assert session.cohort == "demo" and session.no_minimum
    assert type(session.store).__name__ == "NullStore"   # tests reload storage
    # The day's count is the only thing written: no session, audio or database.
    assert files(data) == ["tryout_calls.json"]
    assert set(json.loads((data / "tryout_calls.json").read_text(encoding="utf-8"))) == {"day", "calls"}
    assert session.id not in registry.list_ids()
    assert client.post(f"/api/sessions/{session.id}/video/presign").status_code >= 400
    assert files(data) == ["tryout_calls.json"]


def test_every_other_session_is_still_saved(data):
    session = Session("S3A", capture_audio=True, run_context={"cohort": "study"})
    try:
        assert type(session.store).__name__ == "SessionStore"
        assert (session.store.dir / "manifest.json").is_file()
        assert (session.store.dir / "user_audio.wav").is_file()
    finally:
        session.store.close()


def test_one_call_at_once(data, monkeypatch):
    assert [tryout.claim(), tryout.claim()] == [None, "active"]
    tryout.release()
    assert tryout.claim() is None
    monkeypatch.setenv("TRYOUT_MAX_CALLS", "2")
    assert tryout.claim() is None


def test_ten_a_day_and_a_restart_does_not_reset_it(data, monkeypatch):
    for _ in range(10):
        assert tryout.claim() is None
        tryout.release()
    assert tryout.claim() == "daily"
    monkeypatch.setattr(tryout, "_day", "")          # as after a restart
    assert tryout.claim() == "daily"
    monkeypatch.setenv("TRYOUT_DAILY_CALLS", "11")
    assert tryout.claim() is None
    tryout.release()
    (data / "tryout_calls.json").write_text(json.dumps({"day": "2000-01-01", "calls": 99}), encoding="utf-8")
    monkeypatch.setattr(tryout, "_day", "")          # a new day
    assert tryout.claim() is None


@pytest.mark.parametrize("name,reason", [("TRYOUT_MAX_CALLS", "active"),
                                         ("TRYOUT_DAILY_CALLS", "daily")])
def test_a_full_line_is_told_and_no_call_starts(client, monkeypatch, name, reason):
    monkeypatch.setenv(name, "0")
    assert call(client) == [{"type": "busy", "reason": reason}]
    assert Runner.seen == []


def test_a_call_gives_its_place_back_and_stops_at_the_cap(client, monkeypatch):
    monkeypatch.setattr(tryout, "MAX_SECONDS", 0.2)
    Runner.wait = 5.0
    got = call(client)
    assert got[-1] == {"type": "encounter_complete", "reason": "ceiling"}
    assert tryout._active == 0
    assert tryout.MAX_SECONDS == 0.2 and tryout._today == 1


def test_the_cap_is_ten_minutes():
    assert tryout.MAX_SECONDS == 600


# ---------- the real app, with the fake voice ----------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(port: int, process) -> None:
    for _ in range(200):
        assert process.poll() is None, "server stopped while starting"
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise AssertionError("server did not start")


async def talk(url: str, origin: str) -> list:
    """Say two things, as a microphone would: tone, then quiet."""
    import websockets

    tone = struct.pack("<1600h", *[int(9000 * math.sin(i / 5)) for i in range(1600)])
    quiet = b"\0" * 3200
    got = []
    async with websockets.connect(url, origin=origin, max_size=None) as ws:
        async def listen():
            async for message in ws:
                if isinstance(message, str):
                    got.append(json.loads(message))

        listener = asyncio.create_task(listen())
        for _ in range(2):
            for chunk in [tone] * 20 + [quiet] * 70:
                await ws.send(chunk)
                await asyncio.sleep(0.1)
        listener.cancel()
    return got


def test_a_real_call_leaves_no_trace(tmp_path):
    fake, port = free_port(), free_port()
    store = tmp_path / "data"
    env = {
        "PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "HOST": "127.0.0.1", "PORT": str(port), "DATA_DIR": str(store),
        "TRYOUT_ENABLED": "1", "ARCHIVE_SESSIONS_TO_S3": "0",
        "S3_BUCKET": "uploads-off", "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_CONFIG_FILE": os.devnull, "AWS_EC2_METADATA_DISABLED": "true",
        "REALTIME_MODEL": "cascade-argon-elevenlabs",
        "LLM_BASE_URL": f"http://127.0.0.1:{fake}", "LITELLM_API_KEY": "fake",
        "ELEVENLABS_WS_URL": f"ws://127.0.0.1:{fake}/v1/text-to-dialogue/stream-input",
        "ELEVENLABS_API_KEY": "fake",
    }
    start = ("import dotenv, runpy, sys; sys.path.insert(0, '.'); "
             "dotenv.load_dotenv = lambda *a, **k: False; "
             "runpy.run_module('server.app', run_name='__main__')")
    logs = tmp_path / "server.log"
    with open(logs, "w", encoding="utf-8") as log, open(tmp_path / "fake.log", "w", encoding="utf-8") as fake_log:
        voice = subprocess.Popen(
            [sys.executable, "-m", "tools.load.fake_upstream", "--port", str(fake)],
            cwd=ROOT, stdout=fake_log, stderr=subprocess.STDOUT)
        server = None
        try:
            wait_for(fake, voice)
            server = subprocess.Popen([sys.executable, "-c", start], cwd=ROOT, env=env,
                                      stdout=log, stderr=subprocess.STDOUT)
            wait_for(port, server)
            got = asyncio.run(talk(f"ws://127.0.0.1:{port}/ws/tryout?scenario=S3A",
                                   f"http://127.0.0.1:{port}"))
        finally:
            for process in (server, voice):
                if process:
                    process.terminate()
                    process.wait(timeout=20)

    heard = [m["text"] for m in got if m["type"] == "user_transcript" and m.get("final")]
    said = [m["text"] for m in got if m["type"] == "assistant_text_final" and m.get("text")]
    assert heard and said, sorted({m["type"] for m in got})

    written = files(store)
    assert set(written) <= {"index.db", "tryout_calls.json"}, written
    with sqlite3.connect(store / "index.db") as db:
        for (table,) in db.execute("select name from sqlite_master where type='table'"):
            assert db.execute(f"select count(*) from {table}").fetchone()[0] == 0, table
    text = logs.read_text(encoding="utf-8", errors="replace")
    for sentence in heard + said:
        assert sentence[:30] not in text
