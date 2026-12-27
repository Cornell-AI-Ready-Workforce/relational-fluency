"""CS2's two switches are held by the server, not by the reply model.

A scenario with `switch_check:` has a second model read each learner turn, and
the reply model is told where things stand in one line. Every other scenario is
sent exactly what it was sent before.
"""
import asyncio
import json
import logging

import pytest

from server import realtime_voice_session as rvs
from server import scenarios_v3, switch_check
from server.voice import realtime as voice_rt
from server.voice.cascade import CascadeSocket

from test_audio_recovery import FakeSession, FakeWS
from test_cascade_voice import MODEL, _drive

NAME = "access_then_willing"
ADD = "I will have the access team add you right now."
TIE = "Your buyer sees a payment estimate on their own phone."


def _msg(role, text):
    return {"type": "message", "role": role, "text": text}


def test_only_cs2_turns_it_on():
    ids = sorted(p.name.split("_")[0] for p in scenarios_v3.V3_DIR.glob("*.yaml"))
    assert "CS2" in ids and "S1A" in ids
    on = {sid: scenarios_v3.compile_scenario(sid).switch_check for sid in ids}
    assert {sid: v for sid, v in on.items() if v} == {"CS2": NAME}


@pytest.mark.parametrize("value", ["typo", True, ["x"], {"a": 1}])
def test_a_wrong_value_leaves_it_off(value, caplog):
    spec = {"id": "XX", "interactions": [{"mode": "one_to_one"}], "switch_check": value}
    with caplog.at_level(logging.WARNING):
        assert scenarios_v3._switch_check(spec) is None
    assert "switch_check" in caplog.text


def test_missing_is_off_and_a_room_does_not_take_it():
    assert scenarios_v3._switch_check({"id": "XX", "interactions": []}) is None
    room = {"id": "XX", "interactions": [{"mode": "group"}], "switch_check": NAME}
    assert scenarios_v3._switch_check(room) is None


TURNS = [("LEARNER", "Hello Ray."), ("RAY", "I cannot log in."), ("LEARNER", ADD),
         ("RAY", "Fine."), ("LEARNER", TIE)]


def _answer(**kw):
    out = {"added": False, "added_quote": "", "tied": False, "tied_quote": ""}
    out.update(kw)
    return "```json\n" + json.dumps(out) + "\n```"


def test_each_yes_needs_the_learners_own_words():
    both = _answer(added=True, added_quote=ADD, tied=True, tied_quote=TIE)
    assert switch_check.decide(both, TURNS) == (3, 5)
    made_up = _answer(added=True, added_quote="the team has added him already")
    assert switch_check.decide(made_up, TURNS) == (None, None)
    rays = _answer(added=True, added_quote="I cannot log in")
    assert switch_check.decide(rays, TURNS) == (None, None)


def test_a_benefit_tied_before_the_team_does_not_count():
    early = [("LEARNER", TIE), ("LEARNER", ADD)]
    raw = _answer(added=True, added_quote=ADD, tied=True, tied_quote=TIE)
    assert switch_check.decide(raw, early) == (2, None)


def test_the_line_follows_the_switches_and_what_ray_has_said():
    s = switch_check.Switches()
    assert s.state([]) == "locked"
    s.added = True
    assert s.state([]) == "in_new"
    assert s.state([_msg("assistant", "Right, I just got in now.")]) == "in"
    s.tied = True
    assert s.state([]) == "yes_new"
    assert s.state([_msg("assistant", "I will try it with my next buyer.")]) == "yes"
    assert set(switch_check.LINES) == {"locked", "in_new", "in", "yes_new", "yes"}
    assert all(line.startswith("NOW: ") and "\n" not in line
               for line in switch_check.LINES.values())


class _Http:
    def __init__(self, *answers):
        self.answers, self.sent = list(answers), []

    async def post(self, url, headers=None, json=None):
        self.sent.append(json)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer

        class R:
            def raise_for_status(self):
                pass

            def json(self):
                return {"choices": [{"message": {"content": answer}}]}
        return R()


ITEMS = [_msg("user", "Hello Ray."), _msg("assistant", "I cannot log in."),
         _msg("user", ADD), _msg("assistant", "Fine."), _msg("user", TIE),
         _msg("user", "[no speech]")]


def test_a_switch_stays_on_and_a_failed_check_changes_nothing():
    s = switch_check.Switches()
    http = _Http(_answer(added=True, added_quote=ADD), RuntimeError("down"),
                 "not json", _answer())

    async def run():
        for _ in range(4):
            await s.check(http, "u", "k", ITEMS)
    asyncio.run(run())
    assert s.added and not s.tied
    assert http.sent[0]["model"] == "nto.gemini-4-argon"
    assert "no speech" not in http.sent[0]["messages"][1]["content"]


def _socket(switches):
    sock = CascadeSocket(api_key="k")
    sock.switches = switches
    sock.instructions = "You are Ray."
    return sock


def test_the_reply_model_is_told_only_when_the_check_is_on():
    plain = _socket(None)._messages()
    assert plain[0]["content"] == "You are Ray."
    told = _socket(switch_check.Switches())._messages()
    assert told[0]["content"] == "You are Ray.\n\n" + switch_check.LINES["locked"]


@pytest.mark.parametrize("switched", [False, True])
def test_the_check_runs_beside_the_reply_only_when_on(monkeypatch, switched):
    ran = []

    async def check(self, http, url, api_key, items):
        ran.append([i["text"] for i in items if i.get("role") == "user"])
    monkeypatch.setattr(switch_check.Switches, "check", check)
    real = voice_rt.RealtimeVoiceSession

    def build(*args, **kwargs):
        s = real(*args, **kwargs)
        s.switches = switch_check.Switches() if switched else None
        return s
    monkeypatch.setattr(voice_rt, "RealtimeVoiceSession", build)
    seen, _ = asyncio.run(_drive(monkeypatch))
    system = seen["chat"]["messages"][0]["content"]
    assert ("NOW: " in system) is switched
    assert bool(ran) is switched


@pytest.mark.parametrize("scenario_id", ["CS2", "S1A"])
def test_the_runner_holds_the_switches_across_a_reconnect(monkeypatch, scenario_id):
    real = voice_rt.RealtimeVoiceSession
    monkeypatch.setattr(rvs, "RealtimeVoiceSession",
                        lambda **kw: real(model=MODEL, **kw))

    async def build():
        runner = rvs.RealtimeVoiceSessionRunner(FakeSession(scenario_id), FakeWS())
        first = runner._new_session(instructions="x", voice="Puck")
        again = runner._new_session(instructions="x", voice="Puck")
        return first.switches, again.switches
    first, again = asyncio.run(build())
    if scenario_id == "CS2":
        assert first is again and isinstance(first, switch_check.Switches)
    else:
        assert first is None and again is None
