"""vendor/rf_sim holds byte-for-byte copies of three files from the sim repo
(tools/sim/driver.py, stim.py, sequences.py). NOTICE records where they came
from and their sha256, so an accidental edit is a failing test."""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "rf_sim" / "tools" / "sim"
FILES = ("driver.py", "stim.py", "sequences.py")


def _notice():
    text = (ROOT / "vendor" / "rf_sim" / "NOTICE.md").read_text(encoding="utf-8")
    rows = {}
    for line in text.splitlines():
        parts = [c.strip(" `") for c in line.split("|")]
        if len(parts) >= 4 and parts[1] in FILES:
            rows[parts[1]] = parts[2]
    return text, rows


def test_every_vendored_file_matches_the_hash_in_the_notice():
    _, rows = _notice()
    assert set(rows) == set(FILES)
    for name in FILES:
        got = hashlib.sha256((VENDOR / name).read_bytes()).hexdigest()
        assert got == rows[name], f"{name} was edited; re-vendor with bin/sync-vendor"


def test_the_notice_says_where_it_came_from_and_that_it_is_unmodified():
    text, _ = _notice()
    low = text.lower()
    for needle in ("relational-fluency/tools/sim", "unmodified", "git sha", "copied on"):
        assert needle in low, needle


def test_the_vendored_driver_imports_with_only_the_vendor_path():
    import importlib
    drv = importlib.import_module("tools.sim.driver")
    assert hasattr(drv, "run") and hasattr(drv, "open_test_door")
