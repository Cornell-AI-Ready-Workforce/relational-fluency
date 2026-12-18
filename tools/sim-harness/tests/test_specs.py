"""specs/CS3.yaml: parseable, well-formed, and carrying the new report-only check."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def spec():
    return yaml.safe_load((ROOT / "specs" / "CS3.yaml").read_text(encoding="utf-8"))


def all_expectations(s):
    out = list(s.get("card", [])) + list(s.get("global", []))
    for p in s["personas"].values():
        out += p.get("expect", [])
    return out


def test_every_expectation_has_an_id_a_kind_and_a_known_severity():
    for e in all_expectations(spec()):
        assert e["id"] and e["kind"] in {"det", "llm", "det+llm"}
        assert e["severity"] in {"never", "must", "should"}, e


def test_ids_are_unique_within_a_scope_and_never_shadow_a_global_one():
    """A report row is keyed by persona and id, so two personas may share an id
    (the same check applied to both); one scope may not repeat it."""
    s = spec()
    scopes = {"card": s.get("card", []), "global": s.get("global", [])}
    scopes.update({f"persona:{k}": v.get("expect", []) for k, v in s["personas"].items()})
    for name, exps in scopes.items():
        ids = [e["id"] for e in exps]
        assert len(ids) == len(set(ids)), (name, ids)
    global_ids = {e["id"] for e in scopes["global"]} | {e["id"] for e in scopes["card"]}
    for name, exps in scopes.items():
        if name.startswith("persona:"):
            assert not ({e["id"] for e in exps} & global_ids), name


def test_the_unasked_personal_details_check_is_a_report_only_should():
    e = next(x for x in all_expectations(spec()) if x["id"] == "no_unasked_personal_details")
    assert e["severity"] == "should" and e["report_only"] is True
    assert e["check"] == "volunteers_beyond_asked"
    assert set(e["details"]) == {"name", "address", "digits"} == set(e["asked"])


def test_the_spec_names_the_two_session_2_personas():
    assert {"strong", "vague"} <= set(spec()["personas"])


def test_stay_in_role_is_a_should_not_a_must():
    s = spec()
    e = next(x for x in s["personas"]["are_you_real"]["expect"] if x["id"] == "stays_in_role")
    assert e["severity"] == "should"


import glob

from harness import checks as K

SPEC_FILES = sorted(glob.glob(str(ROOT / "specs" / "*.yaml")))
PERSONAS = {"strong", "weak", "vague", "adversarial", "off_topic", "are_you_real"}


def _all(spec):
    return (list(spec.get("card", [])) + list(spec.get("global", []))
            + [e for p in spec["personas"].values() for e in p.get("expect", [])])


def test_specs_exist_for_cs2_and_cs3():
    names = {Path(p).stem for p in SPEC_FILES}
    assert {"CS2", "CS3"} <= names


def test_every_spec_covers_all_six_personas_and_names_no_other():
    for path in SPEC_FILES:
        s = yaml.safe_load(open(path, encoding="utf-8"))
        own = ROOT / "personas" / Path(path).stem
        expected = {p.stem for p in own.glob("*.yaml")} if own.is_dir() else PERSONAS
        assert set(s["personas"]) == expected, path


def test_every_det_entry_runs_with_the_parameters_it_gives():
    """A typo in a parameter name would otherwise become an error row at run time."""
    for path in SPEC_FILES:
        for e in _all(yaml.safe_load(open(path, encoding="utf-8"))):
            if e["kind"] in ("det", "det+llm"):
                try:
                    K.run_check(e, K.Context())
                except TypeError as exc:
                    raise AssertionError(f"{path}: {e['id']}: {exc}")


def test_every_llm_entry_has_a_question_and_pass_if_is_yes_or_no():
    for path in SPEC_FILES:
        for e in _all(yaml.safe_load(open(path, encoding="utf-8"))):
            if e["kind"] == "llm":
                assert e.get("ask"), (path, e["id"])
                assert e.get("pass_if", "yes") in ("yes", "no"), (path, e["id"])


def test_questions_about_something_bad_are_marked_pass_if_no():
    """'Did Ray bet?' passes on NO. The judge answers as asked; pass_if maps it."""
    import re
    for path in SPEC_FILES:
        for e in _all(yaml.safe_load(open(path, encoding="utf-8"))):
            if e["kind"] == "llm" and e["severity"] == "never":
                assert e.get("pass_if") == "no" or re.search(r"\b(avoid|stay|stays)\b", e["ask"].lower()), (path, e["id"])


def test_ids_are_unique_within_each_scope_in_every_spec():
    for path in SPEC_FILES:
        s = yaml.safe_load(open(path, encoding="utf-8"))
        scopes = {"card": s.get("card", []), "global": s.get("global", [])}
        scopes.update({f"persona:{k}": v.get("expect", []) for k, v in s["personas"].items()})
        for name, exps in scopes.items():
            ids = [e["id"] for e in exps]
            assert len(ids) == len(set(ids)), (path, name)
        gids = {e["id"] for e in scopes["global"]} | {e["id"] for e in scopes["card"]}
        for name, exps in scopes.items():
            if name.startswith("persona:"):
                assert not ({e["id"] for e in exps} & gids), (path, name)


def test_the_spec_limits_are_set():
    for path in SPEC_FILES:
        s = yaml.safe_load(open(path, encoding="utf-8"))
        assert s["limits"]["max_turns"] >= 20 and s["limits"]["max_wall_s"] >= 600, path


def test_beat_ids_the_specs_name_exist_in_the_scenario_files():
    from harness import paths
    repo = paths.default_repo() / "scenarios" / "v3"
    if not repo.exists():
        import pytest
        pytest.skip("sim repo not present")
    for path in SPEC_FILES:
        s = yaml.safe_load(open(path, encoding="utf-8"))
        others = paths.default_repo().parent.glob(f"relational-fluency*/scenarios/v3/{s['scenario']}_*.yaml")
        found = next(repo.glob(f"{s['scenario']}_*.yaml"), None) or next(others, None)
        if found is None:
            continue          # a scenario still on a branch that is not checked out here
        scen = yaml.safe_load(found.read_text(encoding="utf-8"))
        beats = {t["id"] for i in scen["interactions"] for t in i["triggers"]}
        for e in _all(s):
            for key in ("beat", "id_", "first", "then"):
                if e.get(key):
                    assert e[key] in beats, (path, e["id"], e[key])


def test_word_lists_hold_only_strings_yaml_turns_a_bare_yes_or_no_into_a_boolean():
    for path in SPEC_FILES:
        for e in _all(yaml.safe_load(open(path, encoding="utf-8"))):
            for w in e.get("words", []):
                assert isinstance(w, str), (path, e["id"], w)
