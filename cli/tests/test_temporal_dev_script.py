from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


def _test_child_env() -> dict[str, str]:
    """Copy the parent environment without shell startup hooks."""
    env = os.environ.copy()
    env.pop("BASH_ENV", None)
    env.pop("ENV", None)
    return env


def test_temporal_dev_refuses_unsupported_operating_system(tmp_path: Path) -> None:
    """Reject operating systems other than Linux."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uname = fake_bin / "uname"
    uname.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ ${1:-} == -s ]]; then printf 'Darwin\\n'; "
        "else printf 'x86_64\\n'; fi\n"
    )
    uname.chmod(0o755)
    curl = fake_bin / "curl"
    curl.write_text("#!/usr/bin/env bash\nexit 9\n")
    curl.chmod(0o755)

    result = subprocess.run(
        ["bash", str(ROOT / "scripts/temporal-dev.sh")],
        cwd=tmp_path,
        env={**_test_child_env(), "PATH": f"{fake_bin}:/usr/bin:/bin"},
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2
    assert result.stderr == "unsupported Temporal CLI operating system: Darwin\n"


def _linux_run(
    tmp_path: Path, home: Path, *, failing: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run the script as Linux x86_64 with fake download tools that log their calls;
    *failing* names one more tool to replace with a command that exits 1."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    tools = {
        "uname": "if [[ ${1:-} == -s ]]; then echo Linux; else echo x86_64; fi",
        # Archive absent: the first check fails. Any later check passes.
        "sha256sum": 'cat >/dev/null; [[ -e "$CALLS/curl" ]]',
        "curl": (
            'printf \'%s\\n\' "$@" >"$CALLS/curl"; : >"${@: -1}" 2>/dev/null || true'
        ),
        "tar": "printf '#!/usr/bin/env bash\\n' >\"$4/temporal\"",
    }
    if failing:
        tools[failing] = "exit 1"
    for name, body in tools.items():
        (fake_bin / name).write_text(f"#!/usr/bin/env bash\n{body}\n")
        (fake_bin / name).chmod(0o755)
    calls = tmp_path / "calls"
    calls.mkdir()
    env = {
        **_test_child_env(),
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "CALLS": str(calls),
    }
    return subprocess.run(
        ["bash", str(ROOT / "scripts/temporal-dev.sh"), "--version"],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )


def test_linux_run_ignores_inherited_bash_startup_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child Bash process must ignore its parent's startup file."""
    bash_env = tmp_path / "bash_env"
    bash_env.write_text("exit 1\n")
    monkeypatch.setenv("BASH_ENV", str(bash_env))
    home = tmp_path / "home"
    home.mkdir()

    result = _linux_run(tmp_path, home)

    assert result.returncode == 0, result.stderr


def test_the_download_is_staged_outside_the_checkout_and_removed(
    tmp_path: Path,
) -> None:
    """The archive is fetched into a folder under `~/.cache`, never the checkout, and
    that folder is gone once the verified archive is in the tool folder."""
    home = tmp_path / "home"
    home.mkdir()

    result = _linux_run(tmp_path, home)

    assert result.returncode == 0, result.stderr
    fetched = (tmp_path / "calls" / "curl").read_text().split()[-1]
    staging = home / ".cache" / "ge-temporal-dev"
    assert fetched.startswith(f"{staging}/download."), fetched
    assert list(staging.iterdir()) == []
    assert not list((tmp_path / ".ge-data").rglob("download.*"))


def test_the_download_retries_a_transient_failure(tmp_path: Path) -> None:
    """A 5xx from GitHub's release host is retried with curl's doubling backoff, about
    four minutes, because five retries two seconds apart all failed on 2026-11-09."""
    home = tmp_path / "home"
    home.mkdir()

    result = _linux_run(tmp_path, home)

    assert result.returncode == 0, result.stderr
    arguments = (tmp_path / "calls" / "curl").read_text().split()
    assert arguments[arguments.index("--retry") + 1] == "8"
    assert "--retry-delay" not in arguments


def test_a_staging_folder_that_cannot_be_made_stops_the_download(
    tmp_path: Path,
) -> None:
    """A failed `mktemp` ends the run; it must not go on to fetch into `/`."""
    home = tmp_path / "home"
    home.mkdir()

    result = _linux_run(tmp_path, home, failing="mktemp")

    assert result.returncode != 0
    assert not (tmp_path / "calls" / "curl").exists()
