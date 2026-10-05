"""Completion writes and organization submission preserve accepted corpus authority."""

import json
import os
import tempfile
from dataclasses import replace

import pytest
from test_upstream_third_wave import accepted_receipt

from ge_core.plugins.skill2env._upstream import batch, buildaudit, output, submit


@pytest.mark.parametrize("alias", ["symlink", "hardlink", "parent"])
def test_completion_marker_preserves_outside_canaries(tmp_path, alias):
    """Receipt replacement never writes through a linked inode or parent directory."""
    spec, runner, _, attempt = accepted_receipt(tmp_path)
    marker = spec.output / batch.DONE_MARKER
    previous = marker.read_bytes()
    summary = {
        **json.loads(previous),
        "status_counts": {"retained": 1},
        "attempts": [attempt],
    }
    outside = tmp_path / "outside.json"
    outside.write_text("PRIVATE CANARY")
    if alias == "parent":
        linked = tmp_path / "linked-output"
        linked.symlink_to(spec.output, target_is_directory=True)
        with pytest.raises(OSError):
            runner._write_done_marker(replace(spec, output=linked), summary)
        assert marker.read_bytes() == previous
    else:
        marker.unlink()
        if alias == "symlink":
            marker.symlink_to(outside)
        else:
            os.link(outside, marker)
        runner._write_done_marker(spec, summary)
        assert not marker.is_symlink()
        assert json.loads(marker.read_text())["schema_version"] == "1.3"
        assert batch._load_finished_state(spec)["retained_tasks"] == 1
    assert outside.read_text() == "PRIVATE CANARY"
    assert not list(spec.output.glob(".*.tmp"))


def test_completion_marker_keeps_serialization_and_atomic_failure(
    tmp_path, monkeypatch
):
    """Keep ASCII JSON and preserve the receipt if atomic replacement fails."""
    spec, runner, _, attempt = accepted_receipt(tmp_path)
    marker = spec.output / batch.DONE_MARKER
    summary = {
        **json.loads(marker.read_text()),
        "status_counts": {"retained": 1},
        "attempts": [attempt],
    }
    monkeypatch.setattr(batch, "utc_now", lambda: "fixed-time")
    runner._write_done_marker(replace(spec, relative="café"), summary)
    previous = marker.read_bytes()
    assert b"caf\\u00e9" in previous
    assert json.loads(previous)["completed_at"] == "fixed-time"

    def fail_replace(*args, **kwargs):
        """Simulate a filesystem failure after the sibling JSON has been written."""
        raise OSError("replace refused")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError, match="replace refused"):
        runner._write_done_marker(spec, summary)
    assert marker.read_bytes() == previous
    assert not list(spec.output.glob(".*.tmp"))


@pytest.mark.parametrize("publish_failure", [False, True])
def test_org_submission_preserves_corpus_and_cleans_staging(
    tmp_path, monkeypatch, publish_failure
):
    """Publish renamed private copies while original acceptance stays resumable."""
    spec, _, task, attempt = accepted_receipt(tmp_path)
    output.write_corpus_manifest(spec.output, [attempt])
    original = {
        path: path.read_bytes()
        for path in (
            task / "task.toml",
            spec.output / batch.DONE_MARKER,
            spec.output / "_corpus_manifest.json",
        )
    }
    digest = buildaudit.task_digest(task)
    temporary_root = tmp_path / "temporary"
    temporary_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary_root))
    monkeypatch.setattr(submit, "check_auth", lambda: None)
    published = []

    def capture(task_dirs, **kwargs):
        """Inspect actual publication inputs before Harbor returns or fails."""
        published.extend(task_dirs)
        for staged in task_dirs:
            assert staged != task
            assert staged.is_dir()
            assert staged.is_relative_to(temporary_root)
            assert (staged.parent.parent.stat().st_mode & 0o777) == 0o700
            config = submit.validate_harbor_task_toml(
                (staged / "task.toml").read_text()
            )
            assert config.task.name == "new-org/task_sample"
            assert (staged / "instruction.md").read_bytes() == (
                task / "instruction.md"
            ).read_bytes()
        assert kwargs == {"tags": ["checked"], "public": True, "concurrency": 2}
        if publish_failure:
            raise submit.SubmitError("publication failed")
        return 7

    monkeypatch.setattr(submit, "publish", capture)
    if publish_failure:
        with pytest.raises(submit.SubmitError, match="publication failed"):
            submit.submit_tasks(
                [spec.output],
                org="new-org",
                tags=["checked"],
                public=True,
                concurrency=2,
            )
    else:
        assert (
            submit.submit_tasks(
                [spec.output],
                org="new-org",
                tags=["checked"],
                public=True,
                concurrency=2,
            )
            == 7
        )
    assert published
    assert all(not path.exists() for path in published)
    assert list(temporary_root.iterdir()) == []
    assert {path: path.read_bytes() for path in original} == original
    assert buildaudit.task_digest(task) == digest
    assert batch._load_finished_state(spec)["retained_tasks"] == 1


@pytest.mark.parametrize("mode", ["dry-run", "auth-failure", "no-org"])
def test_submission_preserves_dry_run_auth_and_unrenamed_paths(
    tmp_path, monkeypatch, mode
):
    """Keep dry runs and auth failures inert and unrenamed publication direct."""
    spec, _, task, _ = accepted_receipt(tmp_path)
    original = (task / "task.toml").read_bytes()
    temporary_root = tmp_path / "temporary"
    temporary_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary_root))
    called = []

    def auth():
        """Record auth checks and simulate a rejected registry session."""
        called.append("auth")
        if mode == "auth-failure":
            raise submit.SubmitError("no login")

    def capture(task_dirs, **kwargs):
        """Unrenamed submissions publish canonical paths without staging."""
        called.append("publish")
        assert task_dirs == [task]
        return 0

    monkeypatch.setattr(submit, "check_auth", auth)
    monkeypatch.setattr(submit, "publish", capture)
    if mode == "auth-failure":
        with pytest.raises(submit.SubmitError, match="no login"):
            submit.submit_tasks([spec.output], org="new-org")
        assert called == ["auth"]
    elif mode == "dry-run":
        assert submit.submit_tasks([spec.output], org="new-org", dry_run=True) == 0
        assert called == []
    else:
        assert submit.submit_tasks([spec.output]) == 0
        assert called == ["auth", "publish"]
    assert list(temporary_root.iterdir()) == []
    assert (task / "task.toml").read_bytes() == original


def test_org_submission_keeps_same_basename_tasks_distinct(tmp_path, monkeypatch):
    """Give tasks with the same directory name separate publication copies."""
    tasks = []
    for name in ("first", "second"):
        root = tmp_path / name
        root.mkdir()
        _, _, task, _ = accepted_receipt(root)
        (task / "linked-asset").symlink_to("instruction.md")
        tasks.append(task)
    digests = [buildaudit.task_digest(task) for task in tasks]
    monkeypatch.setattr(submit, "check_auth", lambda: None)
    published = []

    def capture(task_dirs, **kwargs):
        """Retain the two publication paths to check uniqueness and later removal."""
        assert len(set(task_dirs)) == 2
        assert all(path not in tasks for path in task_dirs)
        assert [path.name for path in task_dirs] == ["task_sample", "task_sample"]
        assert all((path / "linked-asset").is_symlink() for path in task_dirs)
        assert all(
            os.readlink(path / "linked-asset") == "instruction.md" for path in task_dirs
        )
        published.extend(task_dirs)
        return 0

    monkeypatch.setattr(submit, "publish", capture)
    assert submit.submit_tasks(tasks, org="new-org") == 0
    assert [buildaudit.task_digest(task) for task in tasks] == digests
    assert all(not path.exists() for path in published)


def test_org_submission_cleans_staging_after_rewrite_failure(tmp_path, monkeypatch):
    """A rejected organization rewrite removes its private copied task tree."""
    spec, _, task, _ = accepted_receipt(tmp_path)
    digest = buildaudit.task_digest(task)
    temporary_root = tmp_path / "temporary"
    temporary_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary_root))
    monkeypatch.setattr(submit, "check_auth", lambda: None)
    staged = []

    def fail_rewrite(path, org):
        """Refuse a prepared copy before registry publication."""
        staged.append(path)
        assert path != task
        assert path.is_dir()
        raise submit.SubmitError("rewrite failed")

    monkeypatch.setattr(submit, "rewrite_task_org", fail_rewrite)
    with pytest.raises(submit.SubmitError, match="rewrite failed"):
        submit.submit_tasks([spec.output], org="new-org")
    assert staged and all(not path.exists() for path in staged)
    assert list(temporary_root.iterdir()) == []
    assert buildaudit.task_digest(task) == digest
