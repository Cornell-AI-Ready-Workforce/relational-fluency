"""Every text read and write in the harness names its encoding (UTF-8), so the same bytes come out on macOS, Linux
and Windows. The sim repo enforces the same rule on every .py file under it; this is the harness's own copy of that
check, so the failure shows up here first. Binary opens are exempt."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUNCS = {"read_text", "write_text"}
SKIP = {".venv", "venv", "__pycache__", "runs", "vendor"}


def unpinned(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
        if name not in FUNCS | {"open"}:
            continue
        if name == "open":
            if isinstance(node.func, ast.Attribute) and not (node.args or node.keywords):
                continue
            mode = next((kw.value.value for kw in node.keywords if kw.arg == "mode" and isinstance(kw.value, ast.Constant)), None)
            if mode is None and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                mode = node.args[1].value
            if isinstance(mode, str) and "b" in mode:
                continue
        if any(kw.arg == "encoding" for kw in node.keywords):
            continue
        out.append(f"{path.relative_to(ROOT)}:{node.lineno} {name}()")
    return out


def test_every_text_read_and_write_in_the_harness_pins_its_encoding():
    found = []
    for p in sorted(ROOT.rglob("*.py")):
        if set(p.relative_to(ROOT).parts) & SKIP or any(x.startswith(".venv") for x in p.relative_to(ROOT).parts):
            continue
        found += unpinned(p)
    assert not found, found
