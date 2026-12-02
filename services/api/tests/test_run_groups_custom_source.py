"""Run groups launched over a custom benchmark instead of a canonical publication."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
    RunGroup,
    RunGroupTask,
    Task,
)
from ge_api.routers.run_groups import _comparison_siblings
from ge_api.schemas import RunGroupComparisonSubmitRequest, RunGroupSubmitRequest
from ge_api.services import run_groups as run_groups_service
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
RUN = {"agents": ["nop"], "n_attempts": 2, "sandbox": {"provider": "docker"}}


def _digest(seed: str) -> str:
    """A well-formed sha256 digest derived from `seed`."""
    return "sha256:" + hashlib.sha256(seed.encode()).hexdigest()


async def _custom_benchmark(
    session, *, count: int = 3, archived: bool = False
) -> tuple[UUID, list[Task]]:
    """Forks of accepted benchmark tasks, collected by their owner."""
    parent = Task(
        org="ticket-custom",
        name=f"parent-{uuid4().hex[:6]}",
        version=1,
        digest=_digest(f"parent-{uuid4()}"),
        archive_digest=_digest("parent-archive"),
        contributor_id="dev-admin",
        title="Parent",
        state=ReviewState.ACCEPTED,
        provenance=TaskProvenance.BENCHMARK_REFERENCE,
        visibility=TaskVisibility.BENCHMARK,
    )
    session.add(parent)
    await session.flush()
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name=f"mine-{uuid4().hex[:6]}",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
        archived_at=datetime.now(UTC) if archived else None,
    )
    session.add(benchmark)
    await session.flush()
    forks = []
    for ordinal in range(count):
        fork = Task(
            org=OWNER,
            name=f"{parent.name}-fork-{ordinal}",
            version=1,
            digest=_digest(f"fork-{uuid4()}"),
            archive_digest=_digest(f"fork-archive-{ordinal}"),
            contributor_id=OWNER,
            title=f"Fork {ordinal}",
            state=ReviewState.ACCEPTED,
            provenance=TaskProvenance.BENCHMARK_REFERENCE,
            forked_from_digest=parent.digest,
        )
        session.add(fork)
        await session.flush()
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=fork.task_id,
                task_digest=fork.digest,
            )
        )
        forks.append(fork)
    await session.commit()
    return benchmark.benchmark_id, forks


def _request(benchmark_id: UUID, selection: dict, key: str) -> dict:
    """A launch request body over a custom benchmark."""
    return {
        "custom_benchmark_id": str(benchmark_id),
        "selection": selection,
        "idempotency_key": key,
        "run": RUN,
    }


def test_a_dataset_request_keeps_its_digest() -> None:
    """Recorded from origin/main before the custom source existed."""
    body = RunGroupSubmitRequest.model_validate(
        {
            "dataset_id": str(UUID(int=7)),
            "selection": {
                "mode": "subset",
                "task_ids": [str(UUID(int=1)), str(UUID(int=2))],
            },
            "idempotency_key": "frozen-digest",
            "run": {
                "agents": ["nop"],
                "n_attempts": 4,
                "sandbox": {"provider": "docker"},
            },
        }
    )
    assert run_groups_service.request_intent_digest(body) == (
        "sha256:a0ad4888af4982c505537013de98b29547069b5fb7e967b540361717a09a1e75"
    )


def test_a_request_names_exactly_one_task_source() -> None:
    """A launch must name a dataset or a custom benchmark, not both or neither."""
    selection = {"mode": "all"}
    for sources in (
        {},
        {"dataset_id": str(uuid4()), "custom_benchmark_id": str(uuid4())},
    ):
        with pytest.raises(ValueError, match="exactly one"):
            RunGroupSubmitRequest.model_validate(
                {"selection": selection, "idempotency_key": "k", "run": RUN, **sources}
            )










def test_comparison_siblings_carry_the_custom_source() -> None:
    """Comparison siblings of a custom launch keep its custom source."""
    benchmark_id = uuid4()
    body = RunGroupComparisonSubmitRequest.model_validate(
        {
            "custom_benchmark_id": str(benchmark_id),
            "selection": {"mode": "all"},
            "idempotency_key": "compare",
            "runs": [RUN, RUN],
        }
    )
    siblings = _comparison_siblings(body)
    assert [sibling.custom_benchmark_id for sibling in siblings] == [
        benchmark_id,
        benchmark_id,
    ]
    assert all(sibling.dataset_id is None for sibling in siblings)


