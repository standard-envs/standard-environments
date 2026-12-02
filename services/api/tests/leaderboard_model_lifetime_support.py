"""Shared model setup outlives its preparer; personal setup follows its owner."""

from uuid import uuid4

from analyze_board_public_support import _dataset, _round
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import OWNER, _benchmark
from leaderboard_model_consistency_support import _save

from ge_api.db.tables import (
    User,
)
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.services import leaderboard_model_groups as groups
from ge_api.testing import drain_score_queue, setup_page
from ge_core.ports.identity import Principal, Role


async def _setup(session, audience, *, evidence=False):
    """Write ordered groups as a real editor, admin or personal dataset owner."""
    actor = User(
        user_id=str(uuid4()),
        role=Role.ADMIN if audience == "public" else Role.CONTRIBUTOR,
    )
    session.add(actor)
    await session.flush()
    principal = Principal(user_id=actor.user_id, role=actor.role)
    if audience == "benchmark":
        if evidence:
            benchmark, tasks, _ = await _scored(session)
        else:
            benchmark, tasks = await _benchmark(session, 1)
        session.add(
            CustomBenchmarkShare(
                benchmark_id=benchmark.benchmark_id,
                user_id=actor.user_id,
                can_edit=True,
                granted_by=OWNER,
            )
        )
        await session.flush()
        owner = groups.ModelGroupOwner(benchmark.benchmark_id, principal, benchmark)
    else:
        dataset, tasks, _ = await _dataset(session, tasks=1)
        owner = groups.ModelGroupOwner(dataset, principal, kind=audience)
        if evidence and audience == "public":
            await _round(session, tasks, rewards=(0.7,))
    context = await _save(session, owner, tasks)
    current = await groups.read_model_settings(session, context)
    first = current.groups[0].model_copy(
        update={"model_name": "gpt-test"} if audience == "public" else {}
    )
    context = await groups.write_model_settings(
        session,
        context,
        groups.LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=current.task_ids,
            groups=[
                first,
                first.model_copy(update={"group_id": uuid4(), "name": "Second model"}),
            ],
        ),
    )
    await drain_score_queue(session)
    assert context.row is not None
    await session.refresh(context.row)
    # A personal setup is built as its creator, as shared ones are.
    assert await setup_page(session, context.row) is not None
    return actor, context
