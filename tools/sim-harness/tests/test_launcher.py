"""The launcher swaps in the harness's own server key after tools.sim.serve has
loaded its settings, so the harness never reads .env to learn a key."""
from types import SimpleNamespace

import pytest

from harness import launch_server as L


def test_the_harness_key_replaces_whatever_the_settings_loaded():
    llm = SimpleNamespace(_FILE={"SESSION_KEY": "from-dotenv", "ANTHROPIC_API_KEY": "gw"})
    environ = {"SESSION_KEY": "from-dotenv", "RFH_SESSION_KEY": "k-mine"}
    L.apply_session_key(llm, environ)
    assert llm._FILE["SESSION_KEY"] == "k-mine" and environ["SESSION_KEY"] == "k-mine"
    assert llm._FILE["ANTHROPIC_API_KEY"] == "gw"
    assert "RFH_SESSION_KEY" not in environ


def test_it_refuses_to_start_without_a_harness_key():
    with pytest.raises(SystemExit):
        L.apply_session_key(SimpleNamespace(_FILE={}), {})


def test_the_command_runs_the_launcher_with_the_repos_python_and_no_bytecode(tmp_path):
    from harness import server as S
    cmd = S.launcher_command("/repo/.venv/bin/python", "/h/launch_server.py",
                             port=8801, data_dir=tmp_path / "data", build="cs3-test")
    assert cmd[:2] == ["/repo/.venv/bin/python", "-B"]
    assert cmd[2] == "/h/launch_server.py" and "--port" in cmd and "8801" in cmd
    assert not any("key" in c.lower() for c in cmd), "the key never goes on argv"
