#!/usr/bin/env python3
"""Manage the invite code list on a running server.

    export RF_KEY=...   # the researcher key; sent as a header, never in a URL
    python tools/entry_codes.py add pilot 5        # five new codes, links printed
    python tools/entry_codes.py add internal 3 --prefix INT
    python tools/entry_codes.py return-url pilot 'https://...'
    python tools/entry_codes.py list
    python tools/entry_codes.py remove PLT-XXXXXX

--base chooses the server (default: the deployed site). The list is kept on the
server's data disk; nothing is written locally. Never commit codes.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

BASE = "https://rf.ai-ready-workforce.ai.cornell.edu"


def call(base: str, key: str, doc=None) -> dict:
    req = urllib.request.Request(
        base.rstrip("/") + "/api/entry-codes",
        data=None if doc is None else json.dumps(doc).encode(),
        method="GET" if doc is None else "PUT",
        headers={"X-Researcher-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit(f"{e.code}: {e.read().decode(errors='replace')[:300]}")


def main(argv=None) -> int:
    from server import entry_codes

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default=BASE)
    sub = ap.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add")
    add.add_argument("label", choices=entry_codes.LABELS)
    add.add_argument("count", type=int, nargs="?", default=1)
    add.add_argument("--prefix", default="PLT")
    sub.add_parser("list")
    rm = sub.add_parser("remove")
    rm.add_argument("code")
    ret = sub.add_parser("return-url")
    ret.add_argument("label", choices=entry_codes.LABELS)
    ret.add_argument("url")
    args = ap.parse_args(argv)

    key = os.environ.get("RF_KEY", "")
    if not key and not args.base.startswith("http://127.0.0.1"):
        sys.exit("set RF_KEY to the researcher key")
    doc = call(args.base, key)
    base = args.base.rstrip("/")
    if args.cmd == "list":
        print(f"scenario: {doc['scenario']}")
        for label, url in doc["return_urls"].items():
            print(f"return link ({label}): {url}")
        for code, label in sorted(doc["codes"].items()):
            print(f"{label:9} {base}/join?code={code}")
        return 0
    if args.cmd == "add":
        made = []
        while len(made) < args.count:
            code = entry_codes.new_code(args.prefix.upper())
            if code not in doc["codes"]:
                doc["codes"][code] = args.label
                made.append(code)
        call(args.base, key, doc)
        for code in made:
            print(f"{args.label:9} {base}/join?code={code}")
        return 0
    if args.cmd == "remove":
        if doc["codes"].pop(entry_codes.normalize(args.code), None) is None:
            sys.exit("no such code")
    else:
        doc["return_urls"][args.label] = args.url
    call(args.base, key, doc)
    print("saved")
    return 0


if __name__ == "__main__":
    sys.exit(main())
