"""Synthetic worker preflight and Batch sizing for a frozen team trial."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from ge_cli_core.team import Experiment
from ge_core.gcp_batch.manifest import KEPT_BOOT_DISK
from ge_core.gcp_batch.testing import DIGEST, Harness
from ge_core.harbor.team_contract import team_execution_contracts
from ge_core.ports.runner import TeamResourceRequest, TeamResources
from ge_worker import service as worker_service
from ge_worker.launch_needs import launch_spec
from ge_worker.service import JobService


async def test_preflight_and_launch_share_the_frozen_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADMIT keeps operator replicas and the measured disk through launch."""
    h = Harness(tmp_path)
    base = h.spec()
    base.harbor_job_config.update(agents=[{"name": "team-harness"}], n_attempts=1)
    row: Any = SimpleNamespace(
        job_id=base.job_id,
        harbor_job_config=base.harbor_job_config,
        environment=base.environment,
        environment_kwargs=base.environment_kwargs,
        submitted_by="owner",
    )
    (contract,) = team_execution_contracts(
        {"members": [{"name": "lead", "cli": "a"}, {"name": "watch", "cli": "script"}]},
        Experiment(),
        contract_id=UUID(int=1),
        task_digest=DIGEST,
        package_fingerprint="f" * 64,
        resources=TeamResources(
            play=(TeamResourceRequest(cpus=2, memory_mib=512, replicas=2),),
            setup_sec=40,
        ),
    )
    descriptor = contract.descriptor()
    files = {
        "task.toml": (
            b"[environment]\ncpus=2\nmemory_mb=4096\n[agent]\ntimeout_sec=16000\n"
        )
    }
    monkeypatch.setattr(
        "ge_core.adapters.gcp_batch_runner.read_bundle_files",
        AsyncMock(return_value=files),
    )
    session = AsyncMock()
    session.__aenter__.return_value = session
    session.scalar.return_value = row
    service: Any = JobService.__new__(JobService)
    service._sessionmaker = lambda: session
    service._services = SimpleNamespace(runner_for=lambda _lane: h.runner)
    record = AsyncMock()
    monkeypatch.setattr(worker_service.store, "record_launch_needs", record)
    monkeypatch.setattr(
        worker_service, "measured_agent_disk", AsyncMock(return_value=80)
    )
    await service._keep_launch_need(row.job_id, "run", team_execution=descriptor)
    assert record.await_args is not None
    need = record.await_args.args[1][row.job_id]
    assert (need.cpus, need.memory_mib, need.boot_disk_gb) == (10, 13312, 100)
    assert launch_spec(row.job_id, row).team_execution is None
    spec = launch_spec(
        row.job_id,
        row,
        team_execution=descriptor,
        submitted_by=row.submitted_by,
        environment_kwargs={
            **row.environment_kwargs,
            KEPT_BOOT_DISK: need.boot_disk_gb,
        },
    )
    shape = await h.runner._submit_shape(spec, [DIGEST], {}, spec.environment_kwargs)
    assert shape.need == need
    assert shape.machine_type == "e2-standard-16"
    assert shape.run_seconds == {"agent": 19040}
