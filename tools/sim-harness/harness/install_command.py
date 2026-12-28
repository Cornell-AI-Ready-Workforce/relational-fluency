"""Install the /test-scenario slash command for Claude Code.

The template in commands/ has two placeholders, {{HARNESS}} (where this harness lives) and {{DRAFTS}} (where the
command may write proposed scenario fixes). The rendered file goes to ~/.claude/commands by default.

    python -m harness.install_command [--dest DIR] [--drafts DIR]
"""
from __future__ import annotations

import argparse
from pathlib import Path

from . import paths

TEMPLATE = paths.HARNESS_ROOT / "commands" / "test-scenario.md.template"


def render(template: str, *, harness, drafts) -> str:
    h = str(harness).replace("\\", "/").rstrip("/")
    d = str(drafts).replace("\\", "/").rstrip("/")
    return template.replace("{{HARNESS}}", h).replace("{{DRAFTS}}", d)


def install(dest_dir: Path, *, harness: Path, drafts: Path, template: Path = TEMPLATE) -> Path:
    text = render(Path(template).read_text(encoding="utf-8"), harness=harness, drafts=drafts)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "test-scenario.md"
    if dest.is_symlink():          # an older install linked it to a file in a checkout: replace the link, never write through it
        dest.unlink()
    dest.write_text(text, encoding="utf-8")
    return dest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dest", type=Path, default=Path.home() / ".claude" / "commands")
    ap.add_argument("--drafts", type=Path, default=paths.HARNESS_ROOT / "drafts")
    a = ap.parse_args(argv)
    dest = install(a.dest, harness=paths.HARNESS_ROOT, drafts=a.drafts)
    print(f"installed {dest} (harness {paths.HARNESS_ROOT}, drafts {a.drafts})")
    print("Start a new Claude Code session to see /test-scenario.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
