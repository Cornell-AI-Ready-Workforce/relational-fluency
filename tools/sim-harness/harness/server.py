"""Start, wait for and stop one harness server, and nothing else's."""
from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import List, Optional

from . import env as envmod
from . import paths

HERE = Path(__file__).resolve().parent


def launcher_command(repo_python: str, launcher: str, *, port: int, data_dir, build: str) -> List[str]:
    """argv for the launcher. -B: no bytecode written into the repo checkout.
    The server key is NOT here; it travels in the environment."""
    return [str(repo_python), "-B", str(launcher), "--port", str(port),
            "--data-dir", str(data_dir), "--build", build]


class HarnessServer:
    def __init__(self, *, repo: Path, port: int, run_dir: Path, build: str):
        self.repo, self.port, self.run_dir, self.build = Path(repo), port, Path(run_dir), build
        self.key = secrets.token_urlsafe(24)
        self.url = f"http://127.0.0.1:{port}"
        self.proc: Optional[subprocess.Popen] = None
        self._log = None

    @property
    def data_dir(self) -> Path:
        return self.run_dir / "data"

    def start(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        child_env = envmod.build_child_env(os.environ, data_dir=self.data_dir.resolve(),
                                           port=self.port, session_key=self.key)
        child_env["RFH_REPO"] = str(self.repo)
        cmd = launcher_command(paths.venv_python(self.repo), HERE / "launch_server.py",
                               port=self.port, data_dir=self.data_dir.resolve(), build=self.build)
        self._log = open(self.run_dir / "server.log", "wb")
        self.proc = subprocess.Popen(cmd, env=child_env, cwd=str(self.repo), stdout=self._log,
                                     stderr=subprocess.STDOUT, start_new_session=True)

    def health(self) -> dict:
        with urllib.request.urlopen(f"{self.url}/health", timeout=5) as r:
            return json.loads(r.read())

    def wait_ready(self, timeout: float = 90.0) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited with {self.proc.returncode}; see {self.run_dir / 'server.log'}")
            try:
                h = self.health()
                if h.get("ready") and (h.get("gateway") or {}).get("ok"):
                    return h
                last = h
            except OSError:
                pass
            time.sleep(0.5)
        raise RuntimeError(f"server not ready in {timeout:.0f}s (last health ready={None if last is None else last.get('ready')})")

    def stop(self, grace: float = 10.0) -> Optional[int]:
        """Stop the process this object started, by its PID, and no other."""
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                os.kill(self.proc.pid, signal.SIGKILL)
                self.proc.wait(timeout=5)
        if self._log:
            self._log.close()
        return self.proc.returncode
