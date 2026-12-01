"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from custom_benchmarks_api_support import OWNER
from run_groups_api_support import _benchmark, _request

from ge_api.db.tables import (
    CustomBenchmark,
    CustomBenchmarkTask,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_core.models.task import TaskVisibility

LAB = "dev-lab"


async def _custom(session, actor, count=1):
    """Use launch-ready tasks in a private benchmark shared with an Edit grant."""
    dataset_id, tasks = await _benchmark(session, count=count)
    benchmark = CustomBenchmark(
        owner_id=OWNER,
        name="Execution authority",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    for ordinal, task in enumerate(tasks):
        task.contributor_id = OWNER
        task.visibility = TaskVisibility.PRIVATE
        session.add(
            CustomBenchmarkTask(
                benchmark_id=benchmark.benchmark_id,
                ordinal=ordinal,
                task_id=task.task_id,
                task_digest=task.digest,
            )
        )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=actor,
            granted_by=OWNER,
            can_edit=True,
        )
    )
    await session.flush()
    body = _request(dataset_id, tasks, key="custom-access")
    body.pop("dataset_id")
    body["custom_benchmark_id"] = str(benchmark.benchmark_id)
    return benchmark, tasks, body
