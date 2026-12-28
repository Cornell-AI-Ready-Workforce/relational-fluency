"""The environment a harness-started server gets (plan 3.3, layers 1 and 2).

Built from an allowlist, never inherited: nothing of the parent shell reaches
the server except the few names that make a process run. The cloud-account
variables, the study bucket name and the parent's keys are all absent, archiving
is switched off, and the three variables that stop the AWS SDK from looking for
credentials anywhere else are set.

Guard-rail module: safety.find_aws_references skips this file and safety.py,
because they have to name what they forbid.
"""
from __future__ import annotations

from pathlib import Path
from typing import Mapping

ALLOWED_PARENT = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM")

# Set on every child. The first three stop the SDK from finding credentials in
# ~/.aws or on a metadata endpoint, whatever the parent had.
FIXED = {
    "ARCHIVE_SESSIONS_TO_S3": "0",
    "STORAGE_PREFLIGHT": "0",
    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
    "AWS_CONFIG_FILE": "/dev/null",
    "AWS_EC2_METADATA_DISABLED": "true",
    "PYTHONDONTWRITEBYTECODE": "1",
}
_AWS_FIXED = {"AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "AWS_EC2_METADATA_DISABLED"}
FORBIDDEN_NAMES = ("S3_BUCKET", "SESSION_KEY")


class UnsafeEnvironment(RuntimeError):
    pass


def build_child_env(parent: Mapping[str, str], *, data_dir, port: int, session_key: str) -> dict:
    data_dir = str(data_dir)
    if not Path(data_dir).is_absolute():
        raise UnsafeEnvironment(f"data dir must be an absolute path, got {data_dir!r}")
    if not session_key:
        raise UnsafeEnvironment("the harness needs its own server key (RFH_SESSION_KEY)")
    env = {k: parent[k] for k in ALLOWED_PARENT if k in parent}
    env.update(FIXED)
    env.update(DATA_DIR=data_dir, PORT=str(int(port)), RFH_SESSION_KEY=session_key)
    assert_safe_env(env)
    return env


def assert_safe_env(env: Mapping[str, str]) -> None:
    """Raise UnsafeEnvironment unless `env` is one the harness may hand a server."""
    for name, value in env.items():
        if name.startswith("AWS_") and not (name in _AWS_FIXED and value == FIXED[name]):
            raise UnsafeEnvironment(f"{name} must not reach the server")
        if name in FORBIDDEN_NAMES:
            raise UnsafeEnvironment(f"{name} must not reach the server")
    for name in ("ARCHIVE_SESSIONS_TO_S3", "STORAGE_PREFLIGHT"):
        if env.get(name) != "0":
            raise UnsafeEnvironment(f"{name} must be 0")
    for name in _AWS_FIXED:
        if env.get(name) != FIXED[name]:
            raise UnsafeEnvironment(f"{name} must be {FIXED[name]}")


def redact(env: Mapping[str, str]) -> dict:
    shown = dict(env)
    if "RFH_SESSION_KEY" in shown:
        shown["RFH_SESSION_KEY"] = "<hidden>"
    return shown
