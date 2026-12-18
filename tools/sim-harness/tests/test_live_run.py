"""The pure parts of the live runner: naming, replay resolution, the leak guard's
secrets, and the readable summary."""
import json
import re

import pytest
import yaml

from harness import live_run as L


def test_run_name_has_scenario_persona_seed_and_utc_stamp():
    assert re.fullmatch(r"CS3-strong-s7-\d{8}T\d{6}Z", L.run_name("CS3", "strong", 7))
    assert re.fullmatch(r"CS3-strong-s7-replay-\d{8}T\d{6}Z", L.run_name("CS3", "strong", 7, replay=True))


def test_a_fresh_run_needs_a_persona_and_gets_a_seed():
    a = L.resolve_run(persona="strong", seed=4, replay=None)
    assert (a["persona"], a["seed"], a["replay"]) == ("strong", 4, None)
    with pytest.raises(SystemExit):
        L.resolve_run(persona=None, seed=None, replay=None)


def test_replay_takes_persona_seed_and_plan_from_the_saved_file(tmp_path):
    src = tmp_path / "participant_lines.json"
    src.write_text(json.dumps({"scenario": "CS3", "persona": "vague", "seed": 9,
                               "plan": {"voice": "Alex", "rate": 170, "pauses": [1.0], "opener": "x",
                                        "quirk_turns": {"2": "soon"}},
                               "lines": [{"n": 1, "text": "Hello.", "end": False}], "model": "m"}), encoding="utf-8")
    r = L.resolve_run(persona=None, seed=None, replay=src)
    assert r["persona"] == "vague" and r["seed"] == 9 and r["plan"]["voice"] == "Alex"
    assert r["plan"]["quirk_turns"] == {2: "soon"}
    assert L.resolve_run(persona="vague", seed=9, replay=src)["persona"] == "vague"
    with pytest.raises(SystemExit):
        L.resolve_run(persona="strong", seed=None, replay=src)


def test_replay_of_a_folder_finds_its_lines_file(tmp_path):
    (tmp_path / "participant_lines.json").write_text(json.dumps(
        {"scenario": "CS3", "persona": "strong", "seed": 1, "plan": {"quirk_turns": {}}, "lines": [], "model": "m"}), encoding="utf-8")
    assert L.resolve_run(persona=None, seed=None, replay=tmp_path)["persona"] == "strong"
    with pytest.raises(SystemExit):
        L.resolve_run(persona=None, seed=None, replay=tmp_path / "nope")


def test_the_brief_secrets_are_the_characters_lines_and_cues_long_enough_to_matter(tmp_path):
    spec = {"agents": {"t": {"system_prompt": "- You are Teresa, a customer with a long sentence here.\n- short"}},
            "interactions": [{"triggers": [{"cue": "Say it once as a fact and stop talking now please.",
                                            "on_silence": "Hello?"}]}]}
    p = tmp_path / "CS3_x.yaml"
    p.write_text(yaml.safe_dump(spec), encoding="utf-8")
    secrets = L.brief_secrets(p)
    assert any("long sentence here" in s for s in secrets)
    assert any("Say it once as a fact" in s for s in secrets)
    assert all(len(s.split()) >= 6 for s in secrets)


def test_the_scenario_file_is_found_by_id(tmp_path):
    d = tmp_path / "scenarios" / "v3"
    d.mkdir(parents=True)
    (d / "CS3_payment_mismatch.yaml").write_text("id: CS3\n", encoding="utf-8")
    (d / "CS2_access_before_launch.yaml").write_text("id: CS2\n", encoding="utf-8")
    assert L.scenario_file(tmp_path, "CS3").name == "CS3_payment_mismatch.yaml"
    with pytest.raises(SystemExit):
        L.scenario_file(tmp_path, "ZZ9")


def test_the_summary_shows_who_said_what_what_fired_and_what_was_not_measured():
    res = {"scenario": "CS3", "run": "r", "persona": "strong", "seed": 1, "ended_by": "persona",
           "completed": True, "beats_fired": ["t1_third_time", "t2_identity"], "passed": True,
           "problems": [], "latency_s": {"p50": 2.0, "p90": 2.1}, "plan": {"voice": "Alex", "rate": 170},
           "persona_model": "m", "replay": False}
    tr = [{"n": 1, "speaker": "learner", "text": "Hello."}, {"n": 2, "speaker": "teresa", "text": "I called twice."}]
    cost = {"measured": {"gateway_key_spend_usd": {"before": 1.0, "after": 1.0, "delta": 0.0, "settled": True},
                         "persona_llm": {"calls": 1, "input_tokens": 10, "output_tokens": 5,
                                         "gateway_reported_cost_usd": 0.0, "retries": 0},
                         "voice_characters": {"before": 100, "after": 150, "delta": 50}},
            "counted": {"server_upstream_calls": {"gateway/actor": 1}, "character_text_chars": 15},
            "not_measured": ["tokens and price of the server's own gateway calls"]}
    md = L.render_summary(res, tr, cost, [{"id": "no_unasked_personal_details", "passed": True, "findings": [],
                                           "severity": "should", "report_only": True}])
    for needle in ("strong", "seed 1", "t1_third_time", "learner", "Teresa", "I called twice.",
                   "voice characters", "not measured", "no_unasked_personal_details"):
        assert needle.lower() in md.lower(), needle


def test_the_runner_keeps_its_log_open_until_the_end():
    """A live run crashed writing 'waiting for the spend counter' after the log
    was closed in the server's finally block."""
    import inspect
    src = inspect.getsource(L.main)
    assert src.index("driver_log.close()") > src.index("waiting for the gateway")


def test_max_turns_comes_from_the_spec_unless_given_on_the_command_line():
    spec = {"limits": {"max_turns": 24, "max_wall_s": 780}}
    assert L.resolve_max_turns(spec, None) == 24
    assert L.resolve_max_turns(spec, 10) == 10
    assert L.resolve_max_turns({}, None) == L.DEFAULT_MAX_TURNS
    assert L.resolve_max_turns({"limits": {"max_turns": "x"}}, None) == L.DEFAULT_MAX_TURNS


def test_a_truncated_learner_line_fails_the_run():
    res = {"session_id": "s", "error_frames": [], "user_lines": 3, "character_turns": 3,
           "safety_violations": [], "cleanup_problems": [], "completed": True,
           "line_problems": ["learner line 15 ends mid-sentence: 'Goodbye and'"]}
    assert any("mid-sentence" in p for p in L.run_problems(res))


def test_max_wall_comes_from_the_spec_with_a_safe_default():
    assert L.resolve_max_wall({"limits": {"max_wall_s": 780}}, None) == 780
    assert L.resolve_max_wall({"limits": {"max_wall_s": 780}}, 400) == 400
    assert L.resolve_max_wall({}, None) == L.DEFAULT_MAX_WALL_S
    assert L.resolve_max_wall({"limits": {"max_wall_s": -1}}, None) == L.DEFAULT_MAX_WALL_S


def test_the_summary_says_how_many_probe_turns_were_left_out_of_latency():
    res = {"scenario": "CS3", "run": "r", "persona": "strong", "seed": 1, "ended_by": "persona", "completed": True,
           "beats_fired": [], "passed": True, "problems": [], "latency_s": {"p50": 2.0, "p90": 2.4},
           "plan": {}, "persona_model": "m", "replay": False, "probe_turns_skipped_in_latency": 4}
    cost = {"measured": {"gateway_key_spend_usd": {"before": 1, "after": 1, "delta": 0, "settled": True},
                         "persona_llm": {"calls": 0, "input_tokens": 0, "output_tokens": 0,
                                         "gateway_reported_cost_usd": None, "retries": 0},
                         "voice_characters": {"before": 1, "after": 1, "delta": 0}},
            "counted": {"server_upstream_calls": {}, "character_text_chars": 0}, "not_measured": []}
    assert "4 server-started probe turns left out" in L.render_summary(res, [], cost, [])


def test_a_crash_after_the_session_started_is_reported_as_the_crash_not_as_no_session():
    res = {"session_id": "s_1", "error_frames": [], "user_lines": 0, "character_turns": 0, "safety_violations": [],
           "cleanup_problems": [], "completed": False, "error": "TTSError: say timed out"}
    assert any("say timed out" in p for p in L.run_problems(res))
