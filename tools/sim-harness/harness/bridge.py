"""Client for the gateway bridge (harness/bridge_main.py).

The bridge runs under the repo's python, loads the repo's own settings (so the
gateway key never passes through the harness) and answers one JSON request per
line. Used for the persona LLM and for reading usage counters.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import List, Mapping, Optional

from . import env as envmod
from . import paths

HERE = Path(__file__).resolve().parent


class BridgeError(RuntimeError):
    pass


def parse_cost(headers: Mapping[str, str]) -> Optional[float]:
    """The gateway's own price for one call, from its response header, or None."""
    raw = {k.lower(): v for k, v in headers.items()}.get("x-litellm-response-cost")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def bridge_env(parent: Mapping[str, str], *, repo) -> dict:
    env = {k: parent[k] for k in envmod.ALLOWED_PARENT if k in parent}
    env.update(PYTHONDONTWRITEBYTECODE="1", AWS_SHARED_CREDENTIALS_FILE="/dev/null",
               AWS_CONFIG_FILE="/dev/null", AWS_EC2_METADATA_DISABLED="true", RFH_REPO=str(repo))
    return env


class Bridge:
    def __init__(self, *, command: List[str], env: Mapping[str, str], timeout: float = 120.0,
                 cwd: Optional[str] = None):
        self.command, self.env, self.timeout, self.cwd = command, dict(env), timeout, cwd
        self.proc: Optional[subprocess.Popen] = None
        self._n = 0
        self._answers: "queue.Queue[dict]" = queue.Queue()

    @classmethod
    def for_repo(cls, repo: Path, timeout: float = 120.0) -> "Bridge":
        repo = Path(repo)
        return cls(command=[str(paths.venv_python(repo)), "-B", str(HERE / "bridge_main.py")],
                   env=bridge_env(os.environ, repo=repo), timeout=timeout, cwd=str(repo))

    def __enter__(self) -> "Bridge":
        self.proc = subprocess.Popen(self.command, env=self.env, cwd=self.cwd, text=True, bufsize=1,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        threading.Thread(target=self._read, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=3)

    def _read(self) -> None:
        for line in self.proc.stdout:
            try:
                self._answers.put(json.loads(line))
            except ValueError:
                continue

    def call(self, op: str, **args):
        self._n += 1
        rid = self._n
        try:
            self.proc.stdin.write(json.dumps({"id": rid, "op": op, **args}) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise BridgeError(f"bridge is not running: {exc}")
        while True:
            try:
                ans = self._answers.get(timeout=self.timeout)
            except queue.Empty:
                raise BridgeError(f"{op} timed out after {self.timeout:g}s")
            if ans.get("id") != rid:
                continue
            if not ans.get("ok"):
                raise BridgeError(ans.get("error", "unknown bridge error"))
            return ans["result"]
