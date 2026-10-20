"""Shared safe benchmark display serialization for HTTP and derived reads."""

from ge_api.db.tables import CustomBenchmark
from ge_api.schemas import CustomBenchmarkRead
from ge_core.ports.identity import Principal, Role


def benchmark_read(
    benchmark: CustomBenchmark,
    task_count: int,
    principal: Principal,
    *,
    edit_granted: bool = False,
) -> CustomBenchmarkRead:
    """Serialize caller edit/share authority and benchmark lifecycle."""
    can_share = principal.is_admin or benchmark.owner_id == principal.user_id
    return CustomBenchmarkRead(
        can_edit=(principal.is_admin or principal.role is Role.CONTRIBUTOR)
        and (can_share or edit_granted)
        and benchmark.archived_at is None
        and benchmark.deletion_started_at is None,
        can_share=can_share,
        benchmark_id=benchmark.benchmark_id,
        owner_id=benchmark.owner_id,
        name=benchmark.name,
        description=benchmark.description,
        visibility=benchmark.visibility,
        domain_keys=list(benchmark.domain_keys),
        capability_keys=list(benchmark.capability_keys),
        environment_keys=list(benchmark.environment_keys),
        taxonomy_version=benchmark.taxonomy_version,
        tags=list(benchmark.tags),
        task_count=task_count,
        archived_at=benchmark.archived_at,
        created_at=benchmark.created_at,
        updated_at=benchmark.updated_at,
    )
