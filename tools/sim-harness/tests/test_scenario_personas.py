"""A scenario may bring its own persona cards (personas/<ID>/), and specs may name them."""
from pathlib import Path

from harness import checks as K
from harness import personas as PS
from harness import runset as RS

ROOT = Path(__file__).resolve().parents[1]


def test_the_plan_keeps_personas_outside_the_built_in_six():
    spec = {"personas": {"strong": {}, "too_soft": {}, "too_hard": {}}}
    assert [p["persona"] for p in RS.plan_runs(spec, "quick")] == ["strong", "too_soft", "too_hard"]


def test_a_scenario_card_wins_over_the_shared_one(tmp_path):
    (tmp_path / "strong.yaml").write_text("id: strong\nfrom: shared\n", encoding="utf-8")
    (tmp_path / "TP1").mkdir()
    (tmp_path / "TP1" / "strong.yaml").write_text("id: strong\nfrom: tp1\n", encoding="utf-8")
    assert PS.load_persona("strong", tmp_path, scenario="TP1")["from"] == "tp1"
    assert PS.load_persona("strong", tmp_path, scenario="CS3")["from"] == "shared"


def _ctx(*lines):
    return K.Context(transcript=[{"n": i, "speaker": "jonah", "text": t} for i, t in enumerate(lines, 1)])


def test_max_sentences_counts_sentences_not_pauses_or_times():
    e = {"id": "x", "check": "max_sentences_per_turn", "max": 2}
    assert K.run_check(e, _ctx("Hey! My section's in.", "Um... yeah, practice is 5 to 8 p.m. now."))["passed"]
    out = K.run_check(e, _ctx("Yeah. Sure. I'll sort it."))
    assert out["passed"] is False and out["findings"][0]["n"] == 1


def _call(*rows):
    return K.Context(transcript=[{"n": i, "speaker": s, "text": t} for i, (s, t) in enumerate(rows, 1)])


def test_after_the_learner_signs_off_only_a_short_bye_is_allowed():
    e = {"id": "x", "check": "only_bye_after_signoff"}
    bye = ("learner", "Great, no worries. Talk to you later. Bye.")
    for ok in ("Sounds good. Talk later.", "Okay, see you tomorrow then.", "Bye."):
        assert K.run_check(e, _call(bye, ("jonah", ok)))["passed"], ok
    for bad in ("What does it need, then?", "You still there?", "Bye, but what should the section look like next time around?"):
        assert K.run_check(e, _call(bye, ("jonah", "Bye."), ("jonah", bad)))["passed"] is False, bad


def test_a_question_or_later_learner_line_is_not_a_signoff():
    e = {"id": "x", "check": "only_bye_after_signoff"}
    assert K.run_check(e, _call(("learner", "Can I see you tomorrow?"), ("jonah", "Sure, what time?")))["passed"] is None
    ctx = _call(("learner", "Bye."), ("learner", "Oh wait, one more thing."), ("jonah", "What is it?"))
    assert K.run_check(e, ctx)["passed"]


def test_a_second_bye_is_found_by_the_repeat_check_only():
    bye = ("learner", "Thanks. Bye.")
    once = _call(bye, ("jonah", "Bye."))
    twice = _call(bye, ("jonah", "Bye."), ("jonah", "See you."))
    e = {"id": "x", "check": "one_bye_after_signoff"}
    assert K.run_check(e, once)["passed"]
    out = K.run_check(e, twice)
    assert out["passed"] is False and [f["n"] for f in out["findings"]] == [3]
    assert K.run_check({"id": "y", "check": "only_bye_after_signoff"}, twice)["passed"]


def test_the_tp1_spec_catches_a_silence_instruction_read_aloud():
    import yaml
    spec = yaml.safe_load((ROOT / "specs" / "TP1.yaml").read_text(encoding="utf-8"))
    e = next(x for x in spec["global"] if x["id"] == "no_instruction_phrases")
    assert e["severity"] == "never"
    for bad in ("If they have said goodbye, just say bye.", "Otherwise ask only whether they are still there.",
                "They have gone quiet.", "Say only a short bye."):
        assert K.run_check(e, _ctx(bad))["passed"] is False, bad
    for ok in ("Bye.", "Are you still there?", "If they want, I can send it Friday.", "I'll just say I'm not sure."):
        assert K.run_check(e, _ctx(ok))["passed"], ok
