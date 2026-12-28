"""The bridge: a small process under the REPO's python that holds the gateway key
(it loads .env itself, as the server does) and answers JSON-line requests. The
harness never sees the key. These tests use a stand-in bridge script."""
import sys
import textwrap

import pytest

from harness import bridge as B

ECHO = textwrap.dedent("""
    import json, sys
    for line in sys.stdin:
        req = json.loads(line)
        if req["op"] == "boom":
            print(json.dumps({"id": req["id"], "ok": False, "error": "gateway said no"}), flush=True)
        elif req["op"] == "hang":
            continue
        else:
            print(json.dumps({"id": req["id"], "ok": True, "result": {"echo": req}}), flush=True)
""")


def make(tmp_path, **kw):
    script = tmp_path / "echo_bridge.py"
    script.write_text(ECHO, encoding="utf-8")
    return B.Bridge(command=[sys.executable, str(script)], env={"PATH": "/usr/bin:/bin"}, **kw)


def test_a_request_gets_its_own_answer(tmp_path):
    with make(tmp_path) as b:
        r1 = b.call("ping", n=1)
        r2 = b.call("ping", n=2)
    assert r1["echo"]["n"] == 1 and r2["echo"]["n"] == 2
    assert r1["echo"]["id"] != r2["echo"]["id"]


def test_an_error_answer_raises_with_the_bridges_message(tmp_path):
    with make(tmp_path) as b:
        with pytest.raises(B.BridgeError, match="gateway said no"):
            b.call("boom")


def test_a_hung_request_times_out_instead_of_blocking(tmp_path):
    with make(tmp_path, timeout=0.5) as b:
        with pytest.raises(B.BridgeError, match="timed out"):
            b.call("hang")


def test_the_process_is_stopped_on_exit(tmp_path):
    with make(tmp_path) as b:
        proc = b.proc
        assert proc.poll() is None
    assert proc.poll() is not None


def test_the_bridge_env_has_no_cloud_variables_and_no_key(tmp_path):
    env = B.bridge_env({"PATH": "/p", "HOME": "/h", "AWS_PROFILE": "x", "ANTHROPIC_API_KEY": "k",
                        "S3_BUCKET": "b"}, repo="/r")
    assert "AWS_PROFILE" not in env and "ANTHROPIC_API_KEY" not in env and "S3_BUCKET" not in env
    assert env["AWS_SHARED_CREDENTIALS_FILE"] == "/dev/null" and env["RFH_REPO"] == "/r"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_cost_from_a_response_header_is_read_as_a_number_or_none():
    assert B.parse_cost({"x-litellm-response-cost": "0.00123"}) == 0.00123
    assert B.parse_cost({"x-litellm-response-cost": "not a number"}) is None
    assert B.parse_cost({}) is None


def test_complete_awaits_the_sdks_async_parse_and_returns_text_usage_and_cost_headers():
    """The first live probe failed with "'coroutine' object has no attribute
    'content'": with_raw_response.create() on the async client returns an object
    whose parse() is a coroutine."""
    import asyncio
    from types import SimpleNamespace

    from harness import bridge_main as M

    msg = SimpleNamespace(content=[SimpleNamespace(text="Hello there.")], model="m-1",
                          stop_reason="end_turn", usage=SimpleNamespace(input_tokens=12, output_tokens=3))

    class Raw:
        headers = {"x-litellm-response-cost": "0.0004", "content-type": "application/json"}

        async def parse(self):
            return msg

    class Messages:
        class with_raw_response:
            @staticmethod
            async def create(**kw):
                assert kw["model"] == "m-1" and kw["system"] == "S" and kw["max_tokens"] == 50
                return Raw()

    llm = SimpleNamespace(text_client=lambda: SimpleNamespace(messages=Messages))
    out = asyncio.run(M.op_complete(llm, {"model": "m-1", "system": "S", "max_tokens": 50,
                                          "messages": [{"role": "user", "content": "hi"}]}))
    assert out["text"] == "Hello there."
    assert out["usage"] == {"input_tokens": 12, "output_tokens": 3}
    assert out["headers"] == {"x-litellm-response-cost": "0.0004"}
