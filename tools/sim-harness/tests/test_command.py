"""The /test-scenario slash command definition."""
import re
from pathlib import Path

import pytest
import yaml

from harness import install_command

TEMPLATE = Path(__file__).resolve().parents[1] / "commands" / "test-scenario.md.template"
HARNESS, DRAFTS = "/opt/rfh", "/opt/drafts"


def parts():
    text = install_command.render(TEMPLATE.read_text(encoding="utf-8"), harness=HARNESS, drafts=DRAFTS)
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", text, re.S)
    assert m, "the command needs YAML frontmatter"
    return yaml.safe_load(m.group(1)), m.group(2)


def test_frontmatter_has_a_description_a_hint_and_a_narrow_tool_list():
    fm, _ = parts()
    assert "readiness" in fm["description"].lower()
    assert "<ID>" in fm["argument-hint"] and "--full" in fm["argument-hint"]
    tools = fm["allowed-tools"]
    tools = tools if isinstance(tools, str) else ", ".join(tools)
    assert "bin/test-scenario" in tools
    for forbidden in ("scenarios/v3", "Bash(git", "Bash(rm", "Edit(", "Bash(aws", "Bash(*)"):
        assert forbidden not in tools, forbidden


def test_the_body_says_quick_is_the_default_and_full_needs_confirmation():
    _, body = parts()
    low = body.lower()
    assert "--quick" in low and "default" in low
    assert "--full" in low and "ask" in low
    assert "--dry-run" in body


def test_the_body_forbids_editing_scenarios_committing_pushing_and_calling_aws_or_8765():
    _, body = parts()
    low = body.lower()
    for needle in ("never edit scenarios/v3", "never commit", "never push", "8765", "aws"):
        assert needle in low, needle


def test_the_body_never_calls_inconclusive_ready_and_proposes_fixes_only_as_drafts():
    _, body = parts()
    low = body.lower()
    assert "inconclusive" in low and "never call" in low
    assert DRAFTS in body and "cp " in body


def test_the_body_says_to_run_in_the_background_and_not_to_poll():
    _, body = parts()
    assert "background" in body.lower() and "poll" in body.lower()


def test_the_template_has_only_the_two_placeholders_and_rendering_fills_them_all():
    raw = TEMPLATE.read_text(encoding="utf-8")
    assert set(re.findall(r"\{\{(\w+)\}\}", raw)) == {"HARNESS", "DRAFTS"}
    text = install_command.render(raw, harness=HARNESS, drafts=DRAFTS)
    assert "{{" not in text and f"Bash({HARNESS}/bin/test-scenario:*)" in text and f"Write({DRAFTS}/**)" in text


def test_paths_are_written_with_forward_slashes_even_for_a_windows_style_path():
    text = install_command.render(TEMPLATE.read_text(encoding="utf-8"), harness="C:\\tools\\rfh", drafts="C:\\tools\\drafts")
    assert "C:/tools/rfh/bin/test-scenario" in text and "\\" not in text.split("---")[1]


def test_install_writes_one_file_in_the_given_folder_and_refuses_to_guess_a_missing_template(tmp_path):
    dest = install_command.install(tmp_path / "cmds", harness=Path(HARNESS), drafts=Path(DRAFTS))
    assert dest.name == "test-scenario.md" and dest.read_text(encoding="utf-8").startswith("---")
    with pytest.raises(FileNotFoundError):
        install_command.install(tmp_path / "x", harness=Path(HARNESS), drafts=Path(DRAFTS), template=tmp_path / "missing")


def test_installing_over_a_symlink_replaces_the_link_and_never_writes_through_it(tmp_path):
    original = tmp_path / "elsewhere.md"
    original.write_text("KEEP ME", encoding="utf-8")
    dest_dir = tmp_path / "cmds"
    dest_dir.mkdir()
    (dest_dir / "test-scenario.md").symlink_to(original)
    dest = install_command.install(dest_dir, harness=Path(HARNESS), drafts=Path(DRAFTS))
    assert original.read_text(encoding="utf-8") == "KEEP ME"
    assert not dest.is_symlink() and dest.read_text(encoding="utf-8").startswith("---")
