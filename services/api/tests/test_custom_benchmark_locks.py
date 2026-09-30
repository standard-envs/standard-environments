"""A run group's membership read holds the benchmark until its transaction ends."""

from __future__ import annotations

from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Task, User
from ge_api.services.custom_benchmarks import (
    BenchmarkFields,
    append_forks,
    create_custom_benchmark,
    set_member_order,
)
from ge_api.services.run_groups import _select_custom_tasks
from ge_core.ports.identity import Principal, Role

OWNER = Principal(user_id="lock-owner", role=Role.CONTRIBUTOR)


async def test_membership_cannot_change_under_a_comparison_being_prepared(
    isolated_engine,
) -> None:
    """Code review, PR 575: comparison siblings each select the members, so a
    reorder committing between them would give siblings different tasks."""
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER.user_id, role=Role.CONTRIBUTOR, display_name="L"))
        await seed.flush()
        forks = [
            Task(
                org=OWNER.user_id,
                name=f"lock-fork-{index}",
                version=1,
                digest="sha256:" + uuid4().hex + uuid4().hex,
                contributor_id=OWNER.user_id,
                title=f"Fork {index}",
                forked_from_digest="sha256:" + "d" * 64,
            )
            for index in range(2)
        ]
        seed.add_all(forks)
        await seed.flush()
        benchmark = await create_custom_benchmark(
            seed,
            OWNER,
            BenchmarkFields(
                name="locked",
                description="",
                domain_keys=("software_computing",),
                capability_keys=("coding_software_maintenance",),
                environment_keys=(),
                tags=(),
            ),
        )
        await append_forks(seed, benchmark, forks)
        await seed.commit()
    ids = [fork.task_id for fork in forks]

    async with factory() as preparing, factory() as reordering:
        await _select_custom_tasks(preparing, OWNER, benchmark.benchmark_id, None)
        await reordering.execute(sa.text("SET LOCAL lock_timeout = '250ms'"))
        with pytest.raises(DBAPIError, match="lock timeout"):
            await set_member_order(
                reordering, OWNER, benchmark.benchmark_id, ids[::-1], ids
            )
        await reordering.rollback()
        await preparing.rollback()
