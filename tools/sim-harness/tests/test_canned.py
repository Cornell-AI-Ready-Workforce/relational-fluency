"""What makes a canned run pass. Session 1 has no judge: a run passes only if
the plumbing worked and the safety checks held."""
from harness import canned as C


def result(**kw):
    base = dict(session_id="s_1", error_frames=[], character_turns=5, user_lines=5,
                safety_violations=[], cleanup_problems=[], server_exit=0)
    base.update(kw)
    return base


def test_a_clean_run_passes():
    assert C.problems(result()) == []


def test_each_plumbing_failure_is_named():
    cases = {
        "no session": dict(session_id=None),
        "error frame": dict(error_frames=["boom"]),
        "no character reply": dict(character_turns=0),
        "line not heard": dict(user_lines=0),
        "safety": dict(safety_violations=["archive uploaded something"]),
        "cleanup": dict(cleanup_problems=["port 8801 still bound"]),
    }
    for name, kw in cases.items():
        got = C.problems(result(**kw))
        assert got and name.split()[0] in " ".join(got).lower(), (name, got)


def test_the_script_file_for_a_scenario_is_found_and_has_lines():
    script = C.load_script("CS3")
    assert len(script) >= 4 and all({"name", "text", "voice"} <= set(l) for l in script)
    assert len({l["name"] for l in script}) == len(script)


def test_the_run_folder_name_has_the_scenario_and_a_utc_stamp():
    import re
    name = C.run_name("CS3")
    assert re.fullmatch(r"CS3-canned-\d{8}T\d{6}Z", name), name
