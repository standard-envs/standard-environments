from __future__ import annotations

from pathlib import Path

import pytest

from ge_api import cli


def test_dataset_pipeline_operator_commands_have_explicit_inputs() -> None:
    parser = cli.build_parser()

    sync = parser.parse_args(
        [
            "dataset-pipeline-sync",
            "--catalog",
            "/data/catalog",
            "--converter",
            "/src/converter",
        ]
    )
    start = parser.parse_args(
        ["dataset-pipeline-start", "00000000-0000-0000-0000-000000000001"]
    )

    assert sync.catalog == Path("/data/catalog")
    assert sync.converter == Path("/src/converter")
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
