"""Shared safe benchmark display serialization for HTTP and derived reads."""

from ge_api.schemas import CustomBenchmarkRead
from ge_api.services.benchmark_access import edit_grant_applies
from ge_api.services.custom_benchmarks import OwnedBenchmark
from ge_api.services.task_access import is_published
from ge_core.ports.identity import Principal


def benchmark_read(row: OwnedBenchmark, principal: Principal) -> CustomBenchmarkRead:
    """Serialize caller edit/share authority and benchmark lifecycle."""
    benchmark = row.benchmark
    can_share = principal.is_admin or benchmark.owner_id == principal.user_id
    live = benchmark.archived_at is None and benchmark.deletion_started_at is None
    # Pre-push review (2026-11-05): can_edit keeps meaning Edit access while
    # published, as the leaderboard, Analyze and Prompts settings stay editable;
    # `locked` freezes fields and members.
    can_edit = edit_grant_applies(principal, benchmark) and (
        can_share or row.edit_granted
    )
    return CustomBenchmarkRead(
        can_edit=can_edit,
        can_share=can_share,
        # The launcher follows Edit only where the grant takes effect, as it did before.
        can_launch=live
        and (can_share or can_edit or row.member or is_published(benchmark)),
        can_publish=principal.is_admin and (live or is_published(benchmark)),
        locked=is_published(benchmark) and not principal.is_admin,
        owner_name=row.owner_name,
        published_at=benchmark.published_at,
        listed_at=row.listed_at,
        listing_refreshed_at=row.listing_refreshed_at,
        # This read took `benchmark_access`, the check every Prompts read makes. An
        # unapproved generated member stays fenced by `shared_task`: Prompts serves
        # repository files, not that task, and no kept benchmark held one on 2026-11-02.
        has_prompts=row.kept_by_repository,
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
        task_count=row.task_count,
        archived_at=benchmark.archived_at,
        created_at=benchmark.created_at,
        updated_at=benchmark.updated_at,
    )
