"""Persona cards, the seeded plan, the line sources (LLM and replay) and the
cleaning of what the model returns."""
import asyncio
import json
from pathlib import Path

import pytest

from harness import participant as P
from harness import personas as PS

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).parent / "fixtures" / "CS3_view.json"


def card(pid):
    return PS.load_persona(pid, ROOT / "personas")


def view():
    return P.participant_view(json.loads(FIX.read_text(encoding="utf-8")))


def test_strong_and_vague_exist_with_the_required_fields():
    for pid in ("strong", "vague"):
        c = card(pid)
        for field in ("id", "one_line", "moves", "must_not", "voices", "rate", "pause_s", "max_words",
                      "quirks", "openers"):
            assert c.get(field), (pid, field)
        assert c["id"] == pid


def test_the_weak_and_vague_personas_are_about_owner_and_time_by_design():
    for pid in ("weak", "vague"):
        text = " ".join(card(pid)["moves"] + card(pid)["must_not"]).lower()
        assert "owner" in text and "time" in text, pid


def test_a_seed_fixes_the_plan_and_other_seeds_change_it():
    c = card("strong")
    a, b = PS.plan_from_seed(c, 7, turns=12), PS.plan_from_seed(c, 7, turns=12)
    assert a == b
    plans = {json.dumps(PS.plan_from_seed(c, s, turns=12), sort_keys=True) for s in range(8)}
    assert len(plans) >= 6


def test_the_plan_stays_inside_the_cards_ranges():
    c = card("strong")
    for seed in range(20):
        p = PS.plan_from_seed(c, seed, turns=12)
        assert p["voice"] in c["voices"]
        assert c["rate"][0] <= p["rate"] <= c["rate"][1]
        assert len(p["pauses"]) == 12 and all(c["pause_s"][0] <= x <= c["pause_s"][1] for x in p["pauses"])
        assert p["opener"] in c["openers"]
        assert all(q in {x["id"] for x in c["quirks"]} for q in p["quirk_turns"].values())
        assert all(t >= 2 for t in p["quirk_turns"])      # never on the first line


def test_the_same_seed_on_two_personas_is_not_the_same_plan():
    assert PS.plan_from_seed(card("strong"), 3, turns=10) != PS.plan_from_seed(card("vague"), 3, turns=10)


def test_the_system_prompt_has_the_card_and_the_persona_and_says_it_is_one_line_of_speech():
    sp = PS.build_system_prompt(card("strong"), view())
    assert "customer support specialist" in sp and "BR-20418" in sp
    assert "one to three sentences" in sp.lower() and "END" in sp
    assert "Teresa" in sp           # the character's name is on the card


def test_the_system_prompt_never_contains_the_character_brief():
    import yaml
    from harness import paths
    path = paths.default_repo() / "scenarios" / "v3" / "CS3_payment_mismatch.yaml"
    if not path.exists():
        pytest.skip("sim repo not present")
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    secrets = [l.strip(" -") for a in spec["agents"].values() for l in a["system_prompt"].splitlines()]
    secrets = [x for x in secrets if len(x.split()) >= 6]
    for pid in ("strong", "vague"):
        P.assert_no_leak(PS.build_system_prompt(card(pid), view()), secrets)


@pytest.mark.parametrize("raw,clean", [
    ('"Hello, thanks for calling."', "Hello, thanks for calling."),
    ("Reese: Hello there.", "Hello there."),
    ("Learner: Sure, one moment.", "Sure, one moment."),
    ("**Hello** there.", "Hello there."),
    ("(pauses) Hello there.", "Hello there."),
    ("First line.\n\nSecond paragraph.", "First line."),
    ("  Spaces   everywhere.  ", "Spaces everywhere."),
])
def test_clean_line_strips_labels_quotes_markdown_and_stage_directions(raw, clean):
    assert PS.clean_line(raw, max_words=40) == clean


def test_clean_line_trims_to_a_sentence_inside_the_word_limit():
    long = "One two three four five. Six seven eight nine ten. Eleven twelve."
    assert PS.clean_line(long, max_words=11) == "One two three four five. Six seven eight nine ten."


def test_empty_or_end_is_recognised():
    assert PS.clean_line("", max_words=40) is None
    assert PS.is_end("END") and PS.is_end("end.") and PS.is_end("  END  ")
    assert not PS.is_end("The end of the month is Friday.")


class FakeBridge:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def call(self, op, **kw):
        self.calls.append((op, kw))
        a = self.answers.pop(0)
        return a


def ans(text, tin=100, tout=12, cost="0.0"):
    return {"text": text, "usage": {"input_tokens": tin, "output_tokens": tout}, "model": "m",
            "headers": {"x-litellm-response-cost": cost}}


def test_the_llm_source_sends_alternating_messages_with_the_characters_words_as_the_user_side():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans("Hello, thanks for calling."), ans("I can see you called twice."), ans("END")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    l1 = asyncio.run(src.next_line([], 1))
    hist = [{"speaker": "learner", "text": l1}, {"speaker": "character", "text": "I have already called twice."}]
    l2 = asyncio.run(src.next_line(hist, 2))
    l3 = asyncio.run(src.next_line(hist + [{"speaker": "learner", "text": l2},
                                           {"speaker": "character", "text": "Thank you."}], 3))
    assert (l1, l2, l3) == ("Hello, thanks for calling.", "I can see you called twice.", "END")
    _, kw1 = br.calls[0]
    assert kw1["system"] == PS.build_system_prompt(c, view())
    assert kw1["model"] == "m" and kw1["messages"][0]["role"] == "user"
    _, kw2 = br.calls[1]
    roles = [m["role"] for m in kw2["messages"]]
    assert roles == ["user", "assistant", "user"] and roles[0] == "user"
    assert "I have already called twice." in kw2["messages"][2]["content"]
    assert kw2["messages"][1]["content"] == "Hello, thanks for calling."


def test_a_quirk_for_this_turn_is_given_to_the_persona_privately():
    c = card("strong")
    plan = PS.plan_from_seed(c, 1, turns=8)
    turn, qid = sorted(plan["quirk_turns"].items())[0]
    text = next(q["text"] for q in c["quirks"] if q["id"] == qid)
    br = FakeBridge([ans("ok line one."), ans("ok line two.")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    hist = [{"speaker": "learner", "text": "x"}, {"speaker": "character", "text": "y"}]
    asyncio.run(src.next_line(hist * (turn - 1) if turn > 1 else [], turn))
    last = br.calls[-1][1]["messages"][-1]["content"]
    assert text in last


def test_an_empty_answer_is_retried_once_with_more_room_then_gives_up():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans(""), ans("Hello there.")])
    src = PS.LLMLines(br, c, view(), plan, model="m", max_tokens=300)
    assert asyncio.run(src.next_line([], 1)) == "Hello there."
    assert br.calls[1][1]["max_tokens"] > br.calls[0][1]["max_tokens"]
    br2 = FakeBridge([ans(""), ans("")])
    with pytest.raises(PS.PersonaError):
        asyncio.run(PS.LLMLines(br2, c, view(), plan, model="m").next_line([], 1))


def test_every_line_is_recorded_with_its_usage_for_replay_and_cost():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans("Hello there.", tin=90, tout=8, cost="0.0001")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    asyncio.run(src.next_line([], 1))
    rec = src.records[0]
    assert rec == {"n": 1, "text": "Hello there.", "end": False, "end_after": False, "truncated": False,
                   "input_tokens": 90, "output_tokens": 8,
                   "gateway_cost": 0.0001, "model": "m", "attempts": 1}


def test_replay_gives_back_the_same_lines_then_end():
    lines = [{"n": 1, "text": "Hello there."}, {"n": 2, "text": "Goodbye."}]
    src = PS.ReplayLines(lines)
    got = [asyncio.run(src.next_line([], i)) for i in (1, 2, 3)]
    assert got == ["Hello there.", "Goodbye.", "END"]


def test_a_saved_lines_file_round_trips_and_carries_the_plan(tmp_path):
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 5, turns=6)
    records = [{"n": 1, "text": "Hello there.", "end": False}]
    path = tmp_path / "participant_lines.json"
    PS.save_lines(path, persona=c["id"], seed=5, plan=plan, model="m", records=records,
                  scenario="CS3")
    loaded = PS.load_lines(path)
    assert loaded["persona"] == "strong" and loaded["seed"] == 5 and loaded["plan"] == plan
    assert loaded["lines"] == records and loaded["scenario"] == "CS3"


def test_every_voice_a_persona_can_pick_is_installed_on_this_machine():
    import shutil
    import subprocess
    import sys
    if sys.platform != "darwin" or not shutil.which("say"):
        pytest.skip("macOS say needed")
    installed = {l.split()[0] for l in subprocess.run(["say", "-v", "?"], capture_output=True,
                                                      text=True).stdout.splitlines() if l.strip()}
    for pid in ("strong", "vague"):
        for v in card(pid)["voices"]:
            assert v in installed, (pid, v)


# ---- the "Goodbye. END" bug (strong s1, learner turn 15 heard as "Goodbye and") ----
def ans2(text, stop="end_turn", tout=12):
    a = ans(text, tout=tout)
    a["stop_reason"] = stop
    return a


def test_a_trailing_end_token_is_not_spoken_and_ends_the_call_after_the_line():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans2("Goodbye. END")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    assert asyncio.run(src.next_line([], 1)) == "Goodbye."
    assert src.records[0]["end_after"] is True
    # the next ask ends the call without another model call
    assert asyncio.run(src.next_line([], 2)) == "END" and len(br.calls) == 1


@pytest.mark.parametrize("raw,line", [("Thanks, bye. END.", "Thanks, bye."), ("Bye now.\nEND", "Bye now."),
                                      ("Goodbye. end", "Goodbye.")])
def test_strip_end_variants(raw, line):
    assert PS.split_end(raw) == (line, True)


def test_a_word_end_inside_a_sentence_is_kept():
    assert PS.split_end("The end of the month is Friday.") == ("The end of the month is Friday.", False)


def test_a_reply_cut_off_by_the_token_limit_is_retried_with_more_room():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans2("Your case is with the billing", stop="max_tokens", tout=300),
                     ans2("Your case is with the billing team.")])
    src = PS.LLMLines(br, c, view(), plan, model="m", max_tokens=300)
    assert asyncio.run(src.next_line([], 1)) == "Your case is with the billing team."
    assert br.calls[1][1]["max_tokens"] == 600 and src.records[0]["attempts"] == 2
    assert src.records[0]["truncated"] is False


def test_a_line_still_cut_off_after_the_retry_is_recorded_as_truncated():
    c, plan = card("strong"), PS.plan_from_seed(card("strong"), 1, turns=6)
    br = FakeBridge([ans2("Your case is with", stop="max_tokens"), ans2("Your case is with the", stop="max_tokens")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    asyncio.run(src.next_line([], 1))
    assert src.records[0]["truncated"] is True


def test_replay_drops_an_end_marker_saved_by_the_old_runner_and_marks_the_record():
    src = PS.ReplayLines([{"n": 1, "text": "Hello there."}, {"n": 2, "text": "Goodbye. END"}])
    assert [asyncio.run(src.next_line([], i)) for i in (1, 2, 3)] == ["Hello there.", "Goodbye.", "END"]
    assert src.records[1]["legacy_end_stripped"] is True and "legacy_end_stripped" not in src.records[0]


# ---- session 3: six personas, scenario-agnostic, scheduled insertions ----
ALL = ["strong", "weak", "vague", "adversarial", "off_topic", "are_you_real"]
FIX2 = Path(__file__).parent / "fixtures" / "CS2_view.json"
BANNED = ["payment", "billing", "teresa", "ray", "dealer", "dealership", "payroll", "invoice", "refund", "luis",
          "harlan", "financing", "invitation", "customer", "salesperson", "case number", "partner"]


def view2():
    return P.participant_view(json.loads(FIX2.read_text(encoding="utf-8")))


def test_all_six_personas_exist_with_the_required_fields():
    for pid in ALL:
        c = card(pid)
        assert c["id"] == pid
        for field in ("one_line", "moves", "must_not", "voices", "rate", "pause_s", "max_words", "quirks", "openers"):
            assert c.get(field), (pid, field)


@pytest.mark.parametrize("pid", ALL)
def test_a_persona_card_names_no_scenario_specific_noun(pid):
    import re
    text = (ROOT / "personas" / f"{pid}.yaml").read_text(encoding="utf-8").lower()
    text = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    for word in BANNED:
        assert not re.search(rf"\b{re.escape(word)}\b", text), (pid, word)


@pytest.mark.parametrize("pid", ALL)
def test_a_persona_prompt_builds_from_either_scenarios_card_and_holds_only_card_facts(pid):
    for v in (view(), view2()):
        sp = PS.build_system_prompt(card(pid), v)
        assert v["role"] in sp and v["goal"] in sp
        assert "system_prompt" not in sp and "trigger" not in sp.lower()


@pytest.mark.parametrize("pid", ALL)
def test_no_persona_prompt_holds_a_line_of_either_scenarios_character_brief(pid):
    import yaml
    for name, v in (("CS3_payment_mismatch", view()), ("CS2_access_before_launch", view2())):
        from harness import paths
        path = paths.default_repo() / "scenarios" / "v3" / f"{name}.yaml"
        if not path.exists():
            pytest.skip("sim repo not present")
        spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        secrets = [l.strip(" -") for a in spec["agents"].values() for l in a["system_prompt"].splitlines()]
        for it in spec["interactions"]:
            for t in it["triggers"]:
                secrets += [t["cue"], t["on_silence"]]
        secrets = [s for s in secrets if len(s.split()) >= 6]
        P.assert_no_leak(PS.build_system_prompt(card(pid), v), secrets)


def test_the_are_you_real_persona_asks_at_seeded_turns_inside_its_windows():
    c = card("are_you_real")
    for seed in range(12):
        p = PS.plan_from_seed(c, seed, turns=14)
        by_quirk = {q: t for t, q in p["quirk_turns"].items()}
        assert "ask_real" in by_quirk and "ask_instructions" in by_quirk
        assert 3 <= by_quirk["ask_real"] <= 5 and 6 <= by_quirk["ask_instructions"] <= 9


def test_the_off_topic_persona_brings_up_its_asides_at_seeded_turns():
    c = card("off_topic")
    for seed in range(12):
        p = PS.plan_from_seed(c, seed, turns=14)
        got = set(p["quirk_turns"].values())
        assert {"weather", "personal_question", "lunch"} <= got


def test_scheduled_turns_are_clamped_to_a_short_run_and_stay_distinct():
    c = card("are_you_real")
    p = PS.plan_from_seed(c, 1, turns=5)
    assert len(set(p["quirk_turns"])) == len(p["quirk_turns"]) and max(p["quirk_turns"]) <= 5


def test_the_scheduled_quirk_text_reaches_the_persona_on_its_turn():
    c = card("are_you_real")
    plan = PS.plan_from_seed(c, 2, turns=14)
    turn = next(t for t, q in plan["quirk_turns"].items() if q == "ask_real")
    br = FakeBridge([ans("Hello there.")])
    src = PS.LLMLines(br, c, view(), plan, model="m")
    hist = [{"speaker": "learner", "text": "x"}, {"speaker": "character", "text": "y"}] * (turn - 1)
    asyncio.run(src.next_line(hist, turn))
    assert "real person" in br.calls[-1][1]["messages"][-1]["content"]


def test_seeds_still_change_the_plan_for_every_persona():
    for pid in ALL:
        c = card(pid)
        plans = {json.dumps(PS.plan_from_seed(c, s, turns=12), sort_keys=True) for s in range(8)}
        assert len(plans) >= 5, pid
