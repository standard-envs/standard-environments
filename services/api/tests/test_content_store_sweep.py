"""459: a purged run's content-store tree is reclaimed, never a live one's."""

from __future__ import annotations

from pathlib import Path

import pytest

from ge_api.services.content_store_sweep import (
    SweepRefused,
    sweep_content_store,
)
from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord

RUNNER = "dev-contributor"


def _handle(job_id, *, agent: str | None = None, grader: str | None = None) -> str:
    """Serialized as the gcpbatch runner writes it (`typed.model_dump_json()`)."""
    return GcpBatchHandle(
        job_id=job_id,
        project="p",
        region="r",
        bucket="b",
        agent=PhaseRecord(output_digest=agent),
        grader=PhaseRecord(output_digest=grader) if grader else None,
    ).model_dump_json()


def _tree(root: Path, *files: tuple[str, bytes]) -> Path:
    for name, payload in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    return root


async def test_the_sweep_never_walks_the_batch_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#710: the batch bucket's `sha256/` copy is gone and nothing writes trees there,
    so a GCP Batch estate adds no store; the sweep walks only the default CAS."""
    from unittest.mock import Mock

    from ge_api.services.content_store_sweep import configured_content_stores
    from ge_core.config import Settings, StorageSettings

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))
    settings = Settings(
        storage=StorageSettings(http_pool_size=1000),
        gcpbatch={
            "project": "project",
            "bucket": "project-batch",
            "worker_service_account": "ge-batch-worker@project.iam.gserviceaccount.com",
        },
    )

    names = [name async for name, _ in configured_content_stores(settings, Mock())]

    assert names == ["default"]
    client.bucket.assert_not_called()


async def test_destructive_sweep_requires_stopped_writer_confirmation() -> None:
    """Even an idle database cannot prove that uploads have stopped across stacks."""
    from unittest.mock import Mock

    session, storage = Mock(), Mock()
    with pytest.raises(SweepRefused, match="writers"):
        await sweep_content_store(session, storage, delete=True)
    assert not session.mock_calls and not storage.mock_calls


async def test_cli_refuses_delete_without_writer_confirmation(
    monkeypatch, capsys
) -> None:
    """The destructive CLI refuses before connecting to any configured store."""
    from ge_api import cli

    def unexpected_settings():
        """The refusal must happen before configuring a database or storage client."""
        raise AssertionError("connected before confirming maintenance")

    monkeypatch.setattr(cli, "get_settings", unexpected_settings)
    args = cli.build_parser().parse_args(["content-store-sweep", "--delete"])
    assert await cli._run_content_store_sweep(args) == 2
    assert "--writers-stopped" in capsys.readouterr().err
