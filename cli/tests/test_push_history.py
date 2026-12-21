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
    files = history_files(tmp_path)
    assert [f["path"] for f in files] == [
        "jobs/example/t/result.json",
        "jobs/example/t/session.tar",
    ]
    assert (
        files[0]["digest"]
        == "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
    )
