#!/usr/bin/env python3
"""Export pilot call transcripts, named by invite code, for scoring by hand.

    export AWS_PROFILE=...
    python tools/export_pilot_transcripts.py            # from the bucket
    python tools/export_pilot_transcripts.py --sessions data/sessions   # local

Reads only encounters/pilot/ (read-only) and writes one .txt per call plus
transcripts.csv into data/pilot-export/ (data/ is never committed). Prints
codes and counts, never transcript text.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BUCKET = "relational-fluency-study-data"
PREFIX = "encounters/pilot/"
ROOT = Path(__file__).resolve().parent.parent


def from_bucket(bucket: str, client=None):
    """(session_id, manifest, record) for every pilot call in the bucket."""
    if client is None:
        import boto3
        client = boto3.client("s3")

    def read(key: str):
        try:
            return json.loads(client.get_object(Bucket=bucket, Key=key)["Body"].read())
        except client.exceptions.NoSuchKey:
            return None

    pages = client.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=PREFIX, Delimiter="/")
    for page in pages:
        for cp in page.get("CommonPrefixes") or []:
            sid = cp["Prefix"][len(PREFIX):].rstrip("/")
            yield sid, read(cp["Prefix"] + "manifest.json"), read(cp["Prefix"] + "record.json")


def from_disk(sessions: Path):
    for d in sorted(p for p in sessions.iterdir() if p.is_dir()):
        docs = []
        for name in ("manifest.json", "record.json"):
            try:
                docs.append(json.loads((d / name).read_text(encoding="utf-8")))
            except (OSError, ValueError):
                docs.append(None)
        if (docs[0] or {}).get("cohort") == "pilot":
            yield d.name, docs[0], docs[1]


def cell(text) -> str:
    """A spreadsheet must show what was said, not run it as a formula."""
    s = str(text or "")
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def export(calls, out: Path) -> list:
    out.mkdir(parents=True, exist_ok=True)
    rows, summary = [], []
    for sid, manifest, record in calls:
        manifest, record = manifest or {}, record or {}
        code = manifest.get("participant_key") or record.get("participant_key") or "unknown"
        code = "".join(c for c in str(code) if c.isalnum() or c in "-_") or "unknown"
        turns = record.get("transcript") or []
        started = manifest.get("started_at")
        when = (datetime.fromtimestamp(started, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if started else "")
        lines = [f"code: {code}", f"session: {sid}", f"started: {when}", ""]
        for i, t in enumerate(turns, 1):
            who = "participant" if t.get("role") == "participant" else (t.get("agent_id") or "character")
            lines.append(f"{who}: {t.get('text') or ''}")
            rows.append([code, sid, when, i, who, cell(t.get("text"))])
        (out / f"{code}_{sid}.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        summary.append((code, sid, len(turns)))
    with open(out / "transcripts.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["code", "session_id", "started", "turn", "speaker", "text"])
        w.writerows(rows)
    return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", default=BUCKET)
    ap.add_argument("--sessions", type=Path, help="a local sessions directory instead of the bucket")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "pilot-export")
    args = ap.parse_args(argv)
    calls = from_disk(args.sessions) if args.sessions else from_bucket(args.bucket)
    summary = export(calls, args.out)
    for code, sid, n in sorted(summary):
        print(f"{code}  {sid}  {n} turns" + ("  (no transcript)" if not n else ""))
    print(f"{len(summary)} call(s) written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
