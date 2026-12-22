"""Collect attempts from disk even when the version comes from git."""

from pathlib import Path

from ge_cli._push import history_files


def test_local_job_inventory(tmp_path: Path):
    """Only a recognized task job contributes regular files to a history session."""
    trial = tmp_path / "jobs" / "example" / "t"
    trial.mkdir(parents=True)
    (trial / "result.json").write_bytes(b"{}")
    (trial / "session.tar").write_bytes(b"some evidence")
    (trial / "linked").symlink_to(tmp_path / "private")
    (tmp_path / "private").write_bytes(b"not evidence")
    (tmp_path / "jobs" / "orphan").mkdir()
    (tmp_path / "jobs" / "orphan" / "scratch").write_bytes(b"ignored")
    (trial.parent / "scratch").mkdir()
    (trial.parent / "scratch" / "secret").write_bytes(b"unrelated")
    files = history_files(tmp_path)
    assert [f["path"] for f in files] == [
        "jobs/example/t/result.json",
        "jobs/example/t/session.tar",
    ]
    assert (
        files[0]["digest"]
        == "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    )


def test_push_evals_preserves_package_root(tmp_path: Path):
    """Selecting the mapped directory or a single package keeps its sibling jobs."""
    import subprocess

    from ge_cli._push import push_targets

    cases = tmp_path / "evals"
    for name in ("a", "b"):
        task = cases / name / "task"
        task.mkdir(parents=True)
        (task.parent / "start.sh").write_text("start")
        (task / "task.toml").write_text("[task]")
    (tmp_path / "se.toml").write_text(
        'schema=1\n[tasks]\nroot="evals"\nkind="team-package"'
    )
    for args in (
        ["init", "-q"],
        ["add", "."],
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    both = push_targets([cases])
    assert set(both) == {cases / "a", cases / "b"}
    assert all(both.values())
    for selected in (cases / "a", cases / "a/task"):
        assert list(push_targets([selected])) == [cases / "a"]


def test_shared_history_files():
    """Keep only recognized trial trees, job files and Harbor audit artifacts."""
    from ge_cli_core.job_history import history_member

    trials = {"example": ("trial",)}
    assert history_member("jobs/example/config.json", trials)
    assert history_member("jobs/example/audit/artifacts/identity.json", trials)
    assert not history_member("jobs/example/audit/other", trials)


def test_history_batches_do_not_truncate_a_trial(monkeypatch):
    """Split the listing at job boundaries and identify a single oversized job."""
    import json

    import pytest

    from ge_cli import _push

    meta = {"history_task_id": "target", "allow": []}
    files = [
        dict(
            path=f"jobs/{job}/t/{leaf}",
            size=1,
            digest="sha256:" + "a" * 64,
            executable=False,
        )
        for job in ("a", "b")
        for leaf in ("result.json", "agent/trajectory.json")
    ]
    monkeypatch.setattr(
        _push, "_LIST_BYTES", len(json.dumps({**meta, "files": files[:2]}).encode())
    )
    assert list(_push.history_batches(files, meta)) == [files[:2], files[2:]]
    monkeypatch.setattr(_push, "_LIST_BYTES", 1)
    with pytest.raises(_push.PushRefused, match="jobs/a"):
        list(_push.history_batches(files, meta))
    monkeypatch.setattr(_push, "_LIST_BYTES", 2000)
    # One job has six entries including the jobs folder and the agent folder.
    monkeypatch.setattr(_push, "MAX_BUNDLE_ENTRIES", 6)
    assert list(_push.history_batches(files, meta)) == [files[:2], files[2:]]
    monkeypatch.setattr(_push, "MAX_BUNDLE_ENTRIES", 11)
    assert list(_push.history_batches(files, meta)) == [files]
    monkeypatch.setattr(_push, "MAX_BUNDLE_DECOMPRESSED_BYTES", 2)
    assert list(_push.history_batches(files, meta)) == [files[:2], files[2:]]


def test_history_orders_source_before_earlier_named_regrade(tmp_path):
    """An upload boundary between two jobs cannot orphan the replacement."""
    import json
    from uuid import uuid4

    source = str(uuid4())
    for job, trial, doc in (
        ("a", "grade", {"source_trial": {"action": "regrade", "trial_id": source}}),
        ("z", "original", {}),
    ):
        folder = tmp_path / "jobs" / job / trial
        folder.mkdir(parents=True)
        (folder / "lock.json").write_text(json.dumps(doc))
        (folder / "result.json").write_text(
            json.dumps({"id": source if job == "z" else str(uuid4())})
        )
    assert [file["path"].split("/")[1] for file in history_files(tmp_path)] == [
        "z",
        "z",
        "a",
        "a",
    ]
