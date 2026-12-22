from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from ge_api import cli
from ge_api.services.dataset_pipelines import (
    PipelineRunActive,
    PipelineWorkflowDispatchFailed,
)


def test_dataset_pipeline_operator_commands_have_explicit_inputs() -> None:
    parser = cli.build_parser()

    sync = parser.parse_args(
        [
            "dataset-pipeline-sync",
            "--catalog",
            "/data/catalog",
        ]
    )
    start = parser.parse_args(
        ["dataset-pipeline-start", "00000000-0000-0000-0000-000000000001"]
    )

    assert sync.catalog == Path("/data/catalog")
    assert not hasattr(sync, "converter")
    assert start.as_user == "dev-admin"


async def test_pipeline_start_refuses_non_admin_before_database_or_temporal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("unauthorized command reached infrastructure")

    monkeypatch.setattr(cli, "session_scope", forbidden)
    monkeypatch.setattr(cli, "TemporalDatasetWorkflowClient", forbidden, raising=False)
    args = cli.build_parser().parse_args(
        [
            "dataset-pipeline-start",
            "00000000-0000-0000-0000-000000000001",
            "--as-user",
            "dev-contributor",
        ]
    )

    assert await cli._run_dataset_pipeline_start(args) == 2


async def test_pipeline_start_exits_five_on_a_dispatch_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start whose dispatch failed exits 5 with the cause on stderr."""

    @asynccontextmanager
    async def scope():
        """Yield a placeholder session."""
        yield object()

    async def operator(as_user: str) -> SimpleNamespace:
        """Name the operator the start runs as."""
        del as_user
        return SimpleNamespace(user_id="u1")

    async def admin(session: object, user_id: str) -> SimpleNamespace:
        """Return an admin row for the operator."""
        del session, user_id
        return SimpleNamespace(is_admin=True, user_id="u1")

    async def refused(*args: object, **kwargs: object) -> None:
        """Fail the start as an unreachable Temporal would."""
        del args, kwargs
        raise PipelineWorkflowDispatchFailed(
            "temporal unreachable", run_id=UUID("00000000-0000-0000-0000-0000000000aa")
        )

    monkeypatch.setattr(cli, "_pipeline_operator", operator)
    monkeypatch.setattr(cli, "_ensure_user", admin)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(temporal=None))
    monkeypatch.setattr(cli, "TemporalDatasetWorkflowClient", lambda settings: object())
    monkeypatch.setattr(cli, "start_run", refused)
    args = cli.build_parser().parse_args(
        ["dataset-pipeline-start", "00000000-0000-0000-0000-000000000001"]
    )

    assert await cli._run_dataset_pipeline_start(args) == 5
    assert (
        "dispatch failed: run_id=00000000-0000-0000-0000-0000000000aa: "
        "temporal unreachable"
    ) in capsys.readouterr().err


async def test_pipeline_start_exits_six_naming_the_unfinished_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start refused for the definition's unfinished run exits 6 and prints its id."""

    @asynccontextmanager
    async def scope():
        """Yield a placeholder session."""
        yield object()

    async def operator(as_user: str) -> SimpleNamespace:
        """Name the operator the start runs as."""
        del as_user
        return SimpleNamespace(user_id="u1")

    async def admin(session: object, user_id: str) -> SimpleNamespace:
        """Return an admin row for the operator."""
        del session, user_id
        return SimpleNamespace(is_admin=True, user_id="u1")

    async def active(*args: object, **kwargs: object) -> None:
        """Refuse the start as a definition holding an unfinished run would."""
        del args, kwargs
        raise PipelineRunActive(UUID("00000000-0000-0000-0000-0000000000bb"))

    monkeypatch.setattr(cli, "_pipeline_operator", operator)
    monkeypatch.setattr(cli, "_ensure_user", admin)
    monkeypatch.setattr(cli, "session_scope", scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(temporal=None))
    monkeypatch.setattr(cli, "TemporalDatasetWorkflowClient", lambda settings: object())
    monkeypatch.setattr(cli, "start_run", active)
    args = cli.build_parser().parse_args(
        ["dataset-pipeline-start", "00000000-0000-0000-0000-000000000001"]
    )

    assert await cli._run_dataset_pipeline_start(args) == 6
    assert (
        "dataset pipeline run active: run_id=00000000-0000-0000-0000-0000000000bb"
    ) in capsys.readouterr().err


async def test_unknown_status_and_unauthorized_resume(monkeypatch, capsys) -> None:
    """Status names missing rows. Resume refuses before dispatch."""
    from unittest.mock import AsyncMock, Mock

    from ge_api.services import owner_key_spend

    key = "00000000-0000-0000-0000-000000000001"
    session = AsyncMock()
    session.get.return_value = None
    monkeypatch.setattr(cli, "session_scope", Mock(return_value=session))
    session.__aenter__.return_value = session
    admin = SimpleNamespace(user_id="other", is_admin=True)
    monkeypatch.setattr(cli, "_pipeline_operator", AsyncMock(return_value=admin))
    monkeypatch.setattr(cli, "_ensure_user", AsyncMock(return_value=admin))
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(temporal=None))
    monkeypatch.setattr(cli, "TemporalDatasetWorkflowClient", lambda _: object())
    monkeypatch.setattr(owner_key_spend, "may_spend_owner_keys", lambda *_: False)
    resume = AsyncMock()
    monkeypatch.setattr(cli, "resume_run", resume)
    parser = cli.build_parser()
    assert (
        await cli._run_dataset_pipeline_status(
            parser.parse_args(["dataset-pipeline-status", key])
        )
        == 3
    )
    assert "not found" in capsys.readouterr().err
    assert (
        await cli._run_dataset_pipeline_start(
            parser.parse_args(["dataset-pipeline-resume", key])
        )
        == 2
    )
    resume.assert_not_awaited()
