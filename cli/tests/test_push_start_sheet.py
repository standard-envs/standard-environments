"""`se push` and `se task validate --start-sheet`: what the CLI sends and prints."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import httpx
from test_push import (  # noqa: F401
    login,
    make_task,
    mock_platform,
    runner,
)

from ge_cli import _push
from ge_cli.main import _print_start_sheet, app

_LINES = [
    {"heading": "Containers", "text": "main: image x\u001b[2J.", "fix": None},
    {"heading": "Keys", "text": "Missing: TOKEN.", "fix": "Add one."},
]

#: A fix to paste, as the server sends the approval rows of two images.
_ROWS = 'Add under [metadata.ge.source_images]:\n"a" = "b\u001b[2J"\n"c" = "d"'


def _members(data: bytes) -> dict[str, bytes]:
    """Each packed file's name and content."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        return {m.name: archive.extractfile(m).read() for m in archive}


def test_the_sheet_bundle_holds_contents_only_for_what_the_sheet_reads(
    tmp_path: Path,
) -> None:
    """Every name a push sends is sent, but only recipes and task.toml carry bytes."""
    task = make_task(tmp_path / "task")
    (task / "environment/docker-compose.yaml").write_text(
        "services:\n  world:\n    build: {context: ., dockerfile: world.recipe}\n"
    )
    (task / "environment/world.recipe").write_text("FROM scratch\n")
    (task / "environment/app.py").write_text("print()\n")

    sent = _members(_push.sheet_bundle(task))

    assert set(sent) == set(_members(_push.pack(task)))
    assert {name for name, data in sent.items() if data} == {
        "environment/Dockerfile",
        "environment/docker-compose.yaml",
        "environment/world.recipe",
        "task.toml",
    }


def test_the_launcher_line_is_added_for_a_script_the_server_never_saw(
    tmp_path: Path,
) -> None:
    """In or beside the pushed folder, and never twice."""
    task = make_task(tmp_path / "outer" / "task")
    assert _push.with_launcher(_LINES, task) == _LINES

    (tmp_path / "outer" / "start.sh").write_text("#!/bin/sh\n")
    (added,) = _push.with_launcher(_LINES, task)[len(_LINES) :]
    assert added["text"] == "`start.sh` is not run here."
    assert "environment/docker-compose.yaml" in added["fix"]
    assert _push.with_launcher([*_LINES, added], task) == [*_LINES, added]

    (tmp_path / "outer" / "start.sh").rename(task / "start.sh")
    assert _push.with_launcher(_LINES, task)[len(_LINES) :] == [added]


def test_validate_without_the_flag_sends_nothing_and_names_it(
    tmp_path: Path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The last line names the flag; no request leaves the machine."""
    task = make_task(tmp_path / "task")
    seen = mock_platform(monkeypatch, lambda request: httpx.Response(500))

    result = runner.invoke(
        app, ["task", "validate", str(task), "--skip-run", "--skip-quality"]
    )

    assert "--start-sheet" in result.output.strip().splitlines()[-1]
    assert not seen


def test_validate_prints_the_sheet_when_asked(
    tmp_path: Path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """The server's lines, their fixes and the launcher's, under an unchanged code."""
    task = make_task(tmp_path / "outer" / "task")
    (tmp_path / "outer" / "start.sh").write_text("#!/bin/sh\n")
    command = ["task", "validate", str(task), "--skip-run", "--skip-quality"]
    seen = mock_platform(
        monkeypatch, lambda request: httpx.Response(200, json={"lines": _LINES})
    )
    plain = runner.invoke(app, command)

    result = runner.invoke(app, [*command, "--start-sheet"])

    assert [r.url.path for r in seen] == ["/api/ge/bundles/start-sheet"]
    assert result.exit_code == plain.exit_code
    assert "Containers: main: image x [2J." in result.output
    assert "Keys: Missing: TOKEN.\n      fix: Add one." in result.output
    assert "Launcher: `start.sh` is not run here." in result.output


def test_validate_json_stays_one_document_with_the_sheet_on_stderr(
    tmp_path: Path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """CI parses stdout; the sheet it asked for goes beside it."""
    task = make_task(tmp_path / "task")
    mock_platform(
        monkeypatch, lambda request: httpx.Response(200, json={"lines": _LINES})
    )

    result = runner.invoke(
        app,
        ["task", "validate", str(task), "--skip-run", "--skip-quality", "--json",
         "--start-sheet"],
    )  # fmt: skip

    assert "outcome" in json.loads(result.stdout)
    assert "Keys: Missing: TOKEN." in result.stderr


def test_validate_says_a_sheet_it_could_not_get(
    tmp_path: Path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """A refusal or a dead server changes no exit code."""
    task = make_task(tmp_path / "task")
    command = ["task", "validate", str(task), "--skip-run", "--skip-quality"]
    mock_platform(
        monkeypatch, lambda request: httpx.Response(401, json={"detail": "no key"})
    )
    plain = runner.invoke(app, command)

    result = runner.invoke(app, [*command, "--start-sheet"])

    assert result.exit_code == plain.exit_code
    assert "Start sheet not shown: no key" in result.stderr


def test_push_prints_the_sheet_the_upload_answered(
    tmp_path: Path,
    monkeypatch,
    login,  # noqa: F811
) -> None:
    """No flag: the files were just uploaded."""
    make_task(tmp_path / "task")
    task = {
        "task_id": "id-1",
        "org": "acme",
        "name": "widget",
        "version": 1,
        "state": "draft",
        "visibility": "private",
        "contributor_id": "dev-contributor",
    }
    mock_platform(
        monkeypatch,
        lambda request: httpx.Response(
            201, json={"task": task, "created": True, "start_sheet": _LINES}
        ),
    )

    result = runner.invoke(app, ["push", str(tmp_path / "task")])

    assert result.exit_code == 0, result.output
    assert "Keys: Missing: TOKEN." in result.output


def test_a_fix_of_several_lines_is_printed_line_by_line(tmp_path: Path, capsys) -> None:
    """Rows to paste stay on their own lines, their control codes still off screen."""
    line = {"heading": "Images", "text": "not approved.", "fix": _ROWS}

    _print_start_sheet([line], tmp_path)

    assert capsys.readouterr().out.splitlines()[1:] == [
        "    Images: not approved.",
        "      fix: Add under [metadata.ge.source_images]:",
        '           "a" = "b [2J"',
        '           "c" = "d"',
    ]
