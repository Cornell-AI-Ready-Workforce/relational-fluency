"""The S3 guard rails (plan 3.3): checks before and after a run, and a scan of
the harness's own code for anything that could reach AWS."""
import json
from pathlib import Path

from harness import safety as S

ROOT = Path(__file__).resolve().parents[1]


def test_the_harness_code_has_no_aws_reference_outside_its_two_guard_modules():
    assert S.find_aws_references(ROOT / "harness") == []


def test_the_scan_finds_a_planted_reference(tmp_path):
    (tmp_path / "x.py").write_text("import boto3\nurl = 's3://bucket/key'\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    hits = S.find_aws_references(tmp_path)
    assert sorted(h[1] for h in hits) == [1, 2] and {h[0].name for h in hits} == {"x.py"}


HEALTH_OK = {"storage": {"ok": False, "checked": True, "readable": False,
                         "writable": False, "error_code": "NoCredentialsError"}}


def test_a_server_with_no_storage_access_passes():
    assert S.verify_health({**HEALTH_OK, "session_key_configured": True}, key_expected=True) == []


def test_a_server_that_can_reach_the_bucket_fails():
    for storage in ({"ok": True}, {"readable": True}, {"writable": True}):
        bad = {"storage": {**HEALTH_OK["storage"], **storage}}
        assert S.verify_health({**bad, "session_key_configured": True}, key_expected=True), storage


def test_the_harness_key_must_be_in_force():
    assert S.verify_health({**HEALTH_OK, "session_key_configured": False}, key_expected=True)
    assert S.verify_health({**HEALTH_OK, "session_key_configured": True}, key_expected=True) == []


def _run_dir(tmp_path, archive=None, log="INFO started\n"):
    d = tmp_path / "run"
    (d / "data" / "sessions" / "s_1").mkdir(parents=True)
    (d / "server.log").write_text(log, encoding="utf-8")
    if archive is not None:
        (d / "data" / "sessions" / "s_1" / "archive.json").write_text(json.dumps(archive), encoding="utf-8")
    return d


def test_a_clean_run_dir_passes(tmp_path):
    assert S.verify_run_dir(_run_dir(tmp_path), key="k-secret") == []
    d = _run_dir(tmp_path / "b", archive={"ok": False, "uploaded": [], "failed": []})
    assert S.verify_run_dir(d, key="k-secret") == []


def test_an_archive_that_uploaded_anything_fails(tmp_path):
    d = _run_dir(tmp_path, archive={"ok": True, "uploaded": ["record.json"], "failed": []})
    assert any("archive" in v for v in S.verify_run_dir(d, key="k"))


def test_a_log_that_names_s3_or_the_key_fails(tmp_path):
    d = _run_dir(tmp_path, log="PUT https://s3.amazonaws.com/some-bucket\n")
    assert any("s3" in v.lower() for v in S.verify_run_dir(d, key="k"))
    d2 = _run_dir(tmp_path / "b", log="GET /test?key=k-secret\n")
    assert any("key" in v for v in S.verify_run_dir(d2, key="k-secret"))


def test_the_snapshot_diff_sees_a_new_file_a_change_and_a_removal(tmp_path):
    (tmp_path / "a.txt").write_text("1", encoding="utf-8")
    (tmp_path / "b.txt").write_text("1", encoding="utf-8")
    before = S.snapshot_tree(tmp_path)
    (tmp_path / "a.txt").write_text("22", encoding="utf-8")
    (tmp_path / "b.txt").unlink()
    (tmp_path / "c.txt").write_text("1", encoding="utf-8")
    d = S.diff_snapshots(before, S.snapshot_tree(tmp_path))
    assert d == {"added": ["c.txt"], "removed": ["b.txt"], "changed": ["a.txt"]}


def test_the_snapshot_can_ignore_names(tmp_path):
    (tmp_path / "keep.txt").write_text("1", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_text("1", encoding="utf-8")
    assert list(S.snapshot_tree(tmp_path, ignore=("__pycache__",))) == ["keep.txt"]
