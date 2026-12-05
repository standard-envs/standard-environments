"""Exercise the trace CLI without using a saved login or network."""

from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from typer.testing import CliRunner

from ge_cli import _push, _traces
from ge_cli.main import app


@pytest.fixture
def trace_client(monkeypatch):
    """Supply an isolated login and mocked HTTP context."""
    login = _push.Login("https://example.invalid/api/ge", "synthetic-key")
    http = MagicMock()
    context = MagicMock()
    context.__enter__.return_value = http
    monkeypatch.setattr(_push, "load_login", Mock(return_value=login))
    monkeypatch.setattr(_push, "client", Mock(return_value=context))
    return login, http


def test_push_prints_group_link_and_status(monkeypatch, trace_client) -> None:
    """Pass every specified path and print the finalized trace group address."""
    login, http = trace_client
    result_group = {
        "group_id": "group-1",
        "label": "synthetic group",
        "status": "uploaded",
        "lane_count": 2,
    }
    push = Mock(return_value=[result_group])
    monkeypatch.setattr(_traces, "push", push)

    result = CliRunner().invoke(
        app,
        [
            "traces",
            "push",
            "lead.jsonl",
            "child.jsonl",
            "--folder",
            "Folder",
            "--label",
            "Run",
        ],
    )

    assert result.exit_code == 0, result.output
    push.assert_called_once_with(
        login,
        http,
        [Path("lead.jsonl"), Path("child.jsonl")],
        folder="Folder",
        label="Run",
    )
    assert "synthetic group: uploaded (2 lanes)" in result.output
    assert "https://example.invalid/tasks/traces/group-1" in result.output


def test_ls_passes_folder_filter_and_prints_group_status(
    monkeypatch, trace_client
) -> None:
    """Show readable folders and conversion status, including an empty folder."""
    login, http = trace_client
    listing = Mock(
        return_value=[
            {
                "name": "Folder",
                "groups": [
                    {
                        "group_id": "g",
                        "label": "Run",
                        "status": "ready",
                        "lane_count": 3,
                    },
                ],
            },
            {"name": "Empty", "groups": []},
        ]
    )
    monkeypatch.setattr(_traces, "list_traces", listing)

    result = CliRunner().invoke(app, ["traces", "ls", "--folder", "Folder"])

    assert result.exit_code == 0, result.output
    listing.assert_called_once_with(login, http, "Folder")
    assert "Folder" in result.output
    assert "Run: ready (3 lanes)" in result.output
    assert "Empty" in result.output


def test_trace_upload_refusal_has_nonzero_exit(monkeypatch, trace_client) -> None:
    """A discovery or upload refusal surfaces as a CLI failure."""
    monkeypatch.setattr(
        _traces, "push", Mock(side_effect=_push.PushRefused("invalid layout"))
    )
    result = CliRunner().invoke(
        app, ["traces", "push", "bad.jsonl", "--folder", "Folder"]
    )
    assert result.exit_code == 2
    assert "invalid layout" in result.output
