"""The public tryout: its switch, its two limits, and what a visitor is shown.

A tryout call is labelled "demo" by the server and keeps nothing (see
storage.NullStore). The only thing written anywhere is how many calls have been
started today, so that a restart does not reset the daily limit.

Settings, read on every call:
  TRYOUT_ENABLED      off unless set to 1/true/yes/on
  TRYOUT_MAX_CALLS    calls at once (default 1)
  TRYOUT_DAILY_CALLS  calls started per UTC day (default 10)
"""
from __future__ import annotations

import json
import os
import time
from typing import Optional

from . import storage

SCENARIOS = ("S1A", "S2A", "S3A", "S4A")
MAX_SECONDS = 600.0

_active = 0
_day = ""
_today = 0


def enabled() -> bool:
    return os.getenv("TRYOUT_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _setting(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def _count_path():
    return storage.DATA_DIR / "tryout_calls.json"


def _calls_today(day: str) -> int:
    if _day == day:
        return _today
    try:
        saved = json.loads(_count_path().read_text(encoding="utf-8"))
        return int(saved["calls"]) if saved["day"] == day else 0
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def claim() -> Optional[str]:
    """Take a place for one call. None when taken, else "active" or "daily".
    No await in here, so two sockets cannot both take the last place."""
    global _active, _day, _today
    day = time.strftime("%Y-%m-%d", time.gmtime())
    used = _calls_today(day)
    if used >= _setting("TRYOUT_DAILY_CALLS", 10):
        return "daily"
    if _active >= _setting("TRYOUT_MAX_CALLS", 1):
        return "active"
    _active, _day, _today = _active + 1, day, used + 1
    try:
        storage.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _count_path().write_text(json.dumps({"day": day, "calls": _today}), encoding="utf-8")
    except OSError:
        print("  WARNING: could not save the tryout call count")
    return None


def release() -> None:
    global _active
    _active = max(0, _active - 1)


def brief(scenario) -> dict:
    """What the call page shows before a call: the situation card only."""
    briefing = getattr(scenario, "briefing", None) or {}
    card = briefing.get("card") or {}
    identity = briefing.get("identity") or {}
    return {
        "title": scenario.title,
        "you": {"name": identity.get("name", ""), "role": identity.get("role", "")},
        "situation": card.get("situation") or briefing.get("situation", ""),
        "goal": briefing.get("goal", ""),
        "assets": card.get("assets") or [],
        "parts": card.get("parts") or [],
        "note": card.get("note", ""),
        "cast": [{"id": a.id, "name": a.name} for a in scenario.cast],
    }
