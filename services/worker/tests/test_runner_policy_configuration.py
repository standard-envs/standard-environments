"""A worker-local publication-key fault cannot poison controller-selected jobs."""


def test_mise_worker_loads_local_admission_path(tmp_path):
    """The documented worker command loads .env without exposing a private PEM."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    task = root.joinpath("mise.toml").read_text().split("[tasks.worker]", 1)[1]
    tmp_path.joinpath("mise.toml").write_text(
        "[tasks.worker]" + task.split("[tasks.migrate]", 1)[0]
    )
    key = tmp_path / "recovery-private.pem"
    tmp_path.joinpath(".env").write_text(
        f"GE_RUNNER_ADMISSION_PRIVATE_KEY_FILE='{key}'\n"
    )
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(
        '#!/bin/sh\ntest "$GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE" '
        f'= "{key}"\n'
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["mise", "run", "worker"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": str(bindir) + os.pathsep + os.environ["PATH"],
            "MISE_TRUSTED_CONFIG_PATHS": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
