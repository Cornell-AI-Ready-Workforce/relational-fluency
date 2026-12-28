"""What the persona is allowed to know: the participant card and nothing else.

The fixture is the JSON the server's own /api/scenarios/CS3 returned to a
participant (no researcher key). Everything not whitelisted is dropped, and a
guard compares the finished prompt with the characters' own briefs."""
import json
from pathlib import Path

import pytest
import yaml

from harness import participant as P

FIX = Path(__file__).parent / "fixtures" / "CS3_view.json"
from harness import paths  # noqa: E402

REPO_CS3 = paths.default_repo() / "scenarios" / "v3" / "CS3_payment_mismatch.yaml"


def view():
    return P.participant_view(json.loads(FIX.read_text(encoding="utf-8")))


def test_the_view_keeps_the_card_and_drops_everything_else():
    v = view()
    assert v["title"] == "The payment that does not match"
    assert v["role"] == "customer support specialist"
    assert "Teresa" in v["situation"] and v["goal"].startswith("On this call")
    assert any("BR-20418" in a for a in v["assets"])
    assert v["first_line_example"].startswith("Hello, thanks for calling")
    assert set(v) == {"title", "role", "situation", "goal", "parts", "assets", "first_line_example",
                      "characters"}


def test_researcher_fields_in_the_payload_never_reach_the_view():
    raw = json.loads(FIX.read_text(encoding="utf-8"))
    raw["skill"], raw["variant"] = "customer_service", "B"
    raw["personas"] = {"teresa": {"dial": 3}}
    raw["briefing"]["system_prompt"] = "SECRET BRIEF"
    raw["briefing"]["triggers"] = [{"cue": "SECRET CUE"}]
    text = json.dumps(P.participant_view(raw))
    for secret in ("customer_service", "SECRET", "dial", '"B"'):
        assert secret not in text


def test_the_view_text_is_plain_sentences_a_persona_can_read():
    t = P.view_text(view())
    assert "You are a customer support specialist" in t and "BR-20418" in t
    assert "{" not in t and "http" not in t


def test_the_characters_are_named_by_role_only_never_by_persona_dials():
    assert view()["characters"] == [{"name": "Teresa", "role": "customer"}]


@pytest.mark.skipif(not REPO_CS3.exists(), reason="sim repo not present")
def test_no_line_of_the_characters_brief_or_cues_is_in_the_persona_prompt():
    spec = yaml.safe_load(REPO_CS3.read_text(encoding="utf-8"))
    secrets = []
    for agent in spec["agents"].values():
        secrets += [l.strip(" -") for l in agent["system_prompt"].splitlines()]
    for inter in spec["interactions"]:
        for t in inter["triggers"]:
            secrets += [t["cue"], t["on_silence"]]
    secrets = [x for x in secrets if len(x.split()) >= 6]
    assert len(secrets) > 20
    prompt = P.view_text(view())
    P.assert_no_leak(prompt, secrets)           # passes
    leaked = prompt + "\n" + secrets[3]
    with pytest.raises(P.LeakError):
        P.assert_no_leak(leaked, secrets)


def test_the_leak_guard_ignores_short_common_phrases():
    P.assert_no_leak("Hello there, thanks for calling.", ["Hello there, thanks"])
