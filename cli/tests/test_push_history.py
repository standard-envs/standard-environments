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
