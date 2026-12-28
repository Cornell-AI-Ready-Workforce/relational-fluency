"""The child server's environment is built from an allowlist, never inherited.

Why it matters: a server started from this shell could otherwise pick up the
AWS profile in it and archive synthetic sessions next to study data. These
tests pin the rules in phase1-plan.md section 3.3 (layers 1 and 2).
"""
import pytest

from harness import env as E

HOSTILE_PARENT = {
    "PATH": "/usr/bin:/bin", "HOME": "/Users/x", "LANG": "en_US.UTF-8",
    "AWS_PROFILE": "some-profile", "AWS_DEFAULT_PROFILE": "some-profile",
    "AWS_ACCESS_KEY_ID": "fake-id", "AWS_SECRET_ACCESS_KEY": "fake-secret",
    "AWS_SESSION_TOKEN": "fake-token", "AWS_REGION": "us-east-1",
    "AWS_WEB_IDENTITY_TOKEN_FILE": "/t", "AWS_ROLE_ARN": "fake-role",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/creds",
    "AWS_SHARED_CREDENTIALS_FILE": "/Users/x/.aws/credentials",
    "S3_BUCKET": "a-study-bucket",
    "SESSION_KEY": "real-researcher-key", "ANTHROPIC_API_KEY": "gateway",
    "ELEVENLABS_API_KEY": "eleven", "ARCHIVE_SESSIONS_TO_S3": "1",
    "REALTIME_MODEL": "something-else", "DATA_DIR": "/mnt/efs",
}


def build(**kw):
    return E.build_child_env(HOSTILE_PARENT, data_dir="/tmp/run/data", port=8801,
                             session_key="k-test", **kw)


def test_no_aws_variable_survives_except_the_three_that_disable_it():
    env = build()
    aws = {k: v for k, v in env.items() if k.startswith("AWS_")}
    assert aws == {"AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
                   "AWS_CONFIG_FILE": "/dev/null",
                   "AWS_EC2_METADATA_DISABLED": "true"}


def test_the_study_bucket_and_the_parents_keys_are_not_inherited():
    env = build()
    for name in ("S3_BUCKET", "SESSION_KEY", "ANTHROPIC_API_KEY", "ELEVENLABS_API_KEY",
                 "REALTIME_MODEL"):
        assert name not in env, name


def test_archiving_and_the_bucket_probe_are_off_and_the_data_dir_is_the_runs():
    env = build()
    assert env["ARCHIVE_SESSIONS_TO_S3"] == "0"
    assert env["STORAGE_PREFLIGHT"] == "0"
    assert env["DATA_DIR"] == "/tmp/run/data"
    assert env["PORT"] == "8801"


def test_the_harness_owns_the_server_key_and_it_is_not_the_parents():
    env = build()
    assert env["RFH_SESSION_KEY"] == "k-test"
    assert "real-researcher-key" not in env.values()


def test_bytecode_is_not_written_into_the_repo_checkout():
    assert build()["PYTHONDONTWRITEBYTECODE"] == "1"


def test_only_the_allowlisted_parent_variables_pass_through():
    env = build()
    assert env["PATH"] == "/usr/bin:/bin" and env["HOME"] == "/Users/x"
    extra = set(env) - set(E.ALLOWED_PARENT) - set(E.FIXED)
    assert extra == {"DATA_DIR", "PORT", "RFH_SESSION_KEY"}, extra


def test_assert_safe_env_rejects_each_forbidden_shape():
    ok = build()
    E.assert_safe_env(ok)
    for bad in ({"AWS_PROFILE": "p"}, {"AWS_ACCESS_KEY_ID": "a"}, {"S3_BUCKET": "b"},
                {"ARCHIVE_SESSIONS_TO_S3": "1"}, {"AWS_SHARED_CREDENTIALS_FILE": "/home/x"}):
        with pytest.raises(E.UnsafeEnvironment):
            E.assert_safe_env({**ok, **bad})
    missing = dict(ok)
    del missing["ARCHIVE_SESSIONS_TO_S3"]
    with pytest.raises(E.UnsafeEnvironment):
        E.assert_safe_env(missing)


def test_the_display_form_hides_the_key():
    shown = E.redact(build())
    assert "k-test" not in str(shown) and shown["RFH_SESSION_KEY"] == "<hidden>"


def test_a_relative_data_dir_is_refused():
    with pytest.raises(E.UnsafeEnvironment):
        E.build_child_env({}, data_dir="relative/data", port=8801, session_key="k")
    with pytest.raises(E.UnsafeEnvironment):
        E.build_child_env({}, data_dir="/tmp/run/data", port=8801, session_key="")
