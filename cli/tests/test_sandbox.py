"""Local sandbox checks and ordinary push discovery use the same manifest names."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from ge_cli import _push
from ge_cli.main import app

MINIMAL = '[sandbox]\nname="build"\nsize="large"\n'


def test_push_skips_sandbox_for_older_task_collection(tmp_path: Path) -> None:
    """A sandbox cannot broaden an older collection to include unrelated tasks."""
    (tmp_path / "se.toml").write_text(MINIMAL)
    (tmp_path / "ge.toml").write_text('schema=1\n[tasks]\nkind="team"\nroot="cases"')
    for folder in ("cases", "other"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "task.toml").write_text("[task]")
    assert _push.task_dirs([tmp_path]) == [tmp_path.resolve() / "cases"]


@pytest.mark.parametrize(
    ("raw", "field"),
    [
        (None, "se.toml"),
        ("[broken", "se.toml"),
        ("[tasks]", "[sandbox]"),
        ('[sandbox]\nname="build"', "sandbox.size"),
        ('[sandbox]\nname="build"\nsize="tiny"', "sandbox.size"),
        (MINIMAL, "dockerfile"),
        (MINIMAL + 'privileged="false"', "privileged"),
        (MINIMAL + '[sandbox.access]\nsecrets=["KEY=hidden"]', "access.secrets"),
    ],
)
def test_check_names_the_missing_file_or_bad_field(
    tmp_path: Path, raw: str | None, field: str
) -> None:
    """Show actionable local failures without disclosing bad values."""
    if raw is not None:
        (tmp_path / "se.toml").write_text(raw)
    result = CliRunner().invoke(app, ["sandbox", "check", str(tmp_path)])
    assert result.exit_code == 2
    assert field in result.output and "hidden" not in result.output


def test_check_defaults_and_name_precedence(tmp_path: Path, monkeypatch) -> None:
    """Read the working directory under either name and describe blank starts."""
    monkeypatch.chdir(tmp_path)
    Path("ge.toml").write_text(MINIMAL)
    Path("Dockerfile").touch()
    result = CliRunner().invoke(app, ["sandbox", "check"])
    assert result.exit_code == 0
    for word in ("linux/amd64", "ARM", "idle shell", "CMD", "disk_gb", "100", "true"):
        assert word in result.output
    Path("se.toml").write_text(MINIMAL + '[sandbox.start]\ncommand="run"')
    result = CliRunner().invoke(app, ["sandbox", "check"])
    assert result.exit_code == 0
    assert "run" in result.output and "idle shell" not in result.output
