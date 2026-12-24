"""The bridge process. Runs under the REPO's python, one JSON request per line.

    {"id": 1, "op": "complete", "system": "...", "messages": [...], "model": "...", "max_tokens": 200}
    {"id": 2, "op": "models"}
    {"id": 3, "op": "gateway_spend"}
    {"id": 4, "op": "voice_usage"}

It imports the repo's server.llm, which reads the gateway key from the repo's
own .env, so this file never names or prints a key. Answers carry no key.
Needs: RFH_REPO in the environment.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import urllib.request
from pathlib import Path

REPO = Path(os.environ.get("RFH_REPO", "")).expanduser()


def _headers(llm) -> dict:
    return {"Authorization": f"Bearer {llm.gateway_api_key()}", "User-Agent": "rf-harness/1"}


def _get_json(url: str, headers: dict):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


async def op_complete(llm, req: dict) -> dict:
    client = llm.text_client()
    raw = await client.messages.with_raw_response.create(
        model=req["model"], max_tokens=int(req.get("max_tokens", 200)),
        system=req["system"], messages=req["messages"])
    msg = await raw.parse()
    text = "".join(getattr(b, "text", "") for b in msg.content)
    usage = getattr(msg, "usage", None)
    return {"text": text, "model": getattr(msg, "model", req["model"]),
            "stop_reason": getattr(msg, "stop_reason", None),
            "usage": {"input_tokens": getattr(usage, "input_tokens", None),
                      "output_tokens": getattr(usage, "output_tokens", None)},
            "headers": {k: v for k, v in raw.headers.items() if k.lower().startswith("x-litellm")}}


def op_models(llm, req: dict) -> dict:
    data = _get_json(llm.gateway_base_url().rstrip("/") + "/v1/models", _headers(llm))
    return {"ids": sorted(m.get("id") for m in data.get("data", []))}


def op_gateway_spend(llm, req: dict) -> dict:
    """The gateway's own running total for the key in use, if it will say."""
    data = _get_json(llm.gateway_base_url().rstrip("/") + "/key/info", _headers(llm))
    info = data.get("info", data)
    return {"spend": info.get("spend"), "max_budget": info.get("max_budget")}


def op_voice_usage(llm, req: dict) -> dict:
    """ElevenLabs characters used so far this billing period, if a key is set."""
    key = llm.setting("ELEVENLABS_API_KEY")
    if not key:
        return {"character_count": None, "character_limit": None}
    data = _get_json("https://api.elevenlabs.io/v1/user/subscription",
                     {"xi-api-key": key, "User-Agent": "rf-harness/1"})
    return {"character_count": data.get("character_count"), "character_limit": data.get("character_limit")}


def main() -> int:
    sys.path.insert(0, str(REPO))
    from server import llm

    for line in sys.stdin:
        req = None
        try:
            req = json.loads(line)
            op = req["op"]
            if op == "complete":
                result = asyncio.run(op_complete(llm, req))
            elif op == "models":
                result = op_models(llm, req)
            elif op == "gateway_spend":
                result = op_gateway_spend(llm, req)
            elif op == "voice_usage":
                result = op_voice_usage(llm, req)
            else:
                raise ValueError(f"unknown op {op!r}")
            out = {"id": req.get("id"), "ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001, reported to the caller
            out = {"id": (req or {}).get("id"), "ok": False,
                   "error": llm.redact_key(f"{type(exc).__name__}: {exc}")[:300]}
        print(json.dumps(out), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
