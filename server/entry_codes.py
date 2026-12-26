"""Invite codes: one person, one link, labelled by a list the operator keeps.

The list lives on the data disk (DATA_DIR/entry_codes.json), never in the
repository, and is changed through the researcher-key route
/api/entry-codes (tools/entry_codes.py), so adding a code needs no code change,
deploy or restart. It decides the cohort of everything a code opens: nothing in
the link can.

    {"scenario": "CS2",
     "return_urls": {"pilot": "https://..."},
     "codes": {"<code>": "pilot", "<code>": "internal"}}
"""
from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path
from typing import Optional

from .storage import DATA_DIR, replace_with_retry

PATH = DATA_DIR / "entry_codes.json"

#: The cohorts a code may carry. "study" is not one: study data comes in only
#: through the study links.
LABELS = ("pilot", "internal")
DEFAULT_SCENARIO = "CS2"

# Inside runs.normalize_participant_key's shape, and long enough not to be
# guessed. Stored and compared in upper case.
_CODE_RE = re.compile(r"[A-Z0-9_-]{8,64}")
# No 0/O, 1/I/L: people retype these.
_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


class ListUnreadable(RuntimeError):
    """The list is there and cannot be used."""


def new_code(prefix: str = "PLT") -> str:
    return f"{prefix}-" + "".join(secrets.choice(_ALPHABET) for _ in range(6))


def normalize(raw: Optional[str]) -> str:
    return (raw or "").strip().upper()


def empty() -> dict:
    return {"scenario": DEFAULT_SCENARIO, "return_urls": {}, "codes": {}}


def validate(doc: object) -> dict:
    """The list in canonical form. ValueError names what is wrong with it."""
    from .scenarios_v3 import load_spec

    if not isinstance(doc, dict):
        raise ValueError("the list must be a JSON object")
    unknown = sorted(set(doc) - {"scenario", "return_urls", "codes"})
    if unknown:
        raise ValueError(f"unknown field(s): {', '.join(unknown)}")
    scenario = str(doc.get("scenario") or DEFAULT_SCENARIO)
    try:
        load_spec(scenario)
    except Exception as e:  # noqa: BLE001, any failure means it cannot be served
        raise ValueError(f"unknown scenario: {scenario!r}") from e
    urls = doc.get("return_urls") or {}
    if not isinstance(urls, dict):
        raise ValueError("return_urls must be an object")
    for label, url in urls.items():
        if label not in LABELS:
            raise ValueError(f"return_urls: unknown label {label!r}")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError(f"return_urls[{label!r}] must be an https:// link")
    raw_codes = doc.get("codes") or {}
    if not isinstance(raw_codes, dict):
        raise ValueError("codes must be an object of code: label")
    codes: dict = {}
    for raw, label in raw_codes.items():
        code = normalize(raw)
        if not _CODE_RE.fullmatch(code):
            raise ValueError(f"bad code {raw!r}: 8 to 64 of A-Z, 0-9, - and _")
        if label not in LABELS:
            raise ValueError(f"code {raw!r}: label must be one of {', '.join(LABELS)}")
        if code in codes:
            raise ValueError(f"code {raw!r} is listed twice")
        codes[code] = label
    return {"scenario": scenario, "return_urls": dict(urls), "codes": codes}


def load(path: Optional[Path] = None) -> dict:
    """The current list; empty when none has been uploaded."""
    p = path or PATH
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return empty()
    except OSError as e:
        raise ListUnreadable(f"{type(e).__name__}: {e}") from e
    try:
        return validate(json.loads(text))
    except ValueError as e:
        raise ListUnreadable(str(e)) from e


def save(doc: object) -> dict:
    """Validate, then replace the list in one step."""
    clean = validate(doc)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_name(f"{PATH.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(clean, indent=2), encoding="utf-8")
    replace_with_retry(tmp, PATH)
    return clean


def return_url(cohort: str) -> str:
    """Where a finished code-link call goes back to. Empty when none is set."""
    try:
        return load()["return_urls"].get(cohort, "")
    except ListUnreadable as e:
        print(f"  WARNING: the invite code list is unreadable: {e}")
        return ""
