"""A labelled, listed benchmark and the listing-pass steps the public by-task, measures
and listing-shape tests share."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import sqlalchemy as sa
from analyze_board_support import _scored
from custom_benchmark_rounds_api_support import (
    ADMIN,
    FINISHED,
    OWNER,
    _group,
    _slot_revision,
    _trial,
)
from run_ends_support import _slot
from test_score_projection import _sessions

from ge_api.db.tables import (
    PublicBenchmark,
    PublicBenchmarkPart,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import public_benchmarks
from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    read_model_settings,
    write_model_settings,
)
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.public_benchmarks import refresh_listed
from ge_api.services.score_projection import project_pending
from ge_api.testing import drain_score_queue
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.task_taxonomy import (
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TaxonomyAxis,
)

DOMAINS = [t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.DOMAIN)]
CAPABILITIES = [t.key for t in TAXONOMY_REGISTRY.terms_for(TaxonomyAxis.CAPABILITY)]
#: Tasks per domain: 33 labelled and three domains of five or more pass the gate;
#: domain 2's pairs hold four tasks each, under five, and domain 3 is thin.
SIZES = (12, 10, 8, 3)
#: A model's reward on a task of domain d and capability c.
MODELS = {
    "model-a": lambda d, c: round(0.1 * (d + 1) + 0.05 * c, 2),
    "model-b": lambda d, c: round(0.9 - 0.1 * d - 0.05 * c, 2),
}


async def _label(session, task, domain: str, capability: str) -> None:
    """Give a task the accepted run and primary labels a classifier writes for it."""
    run = TaskTaxonomyClassificationRun(
        task_id=task.task_id,
        evidence_digest="sha256:" + "3" * 64,
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version=TAXONOMY_CLASSIFIER_VERSION,
        provider="openrouter",
        requested_model="typesafe/jev-1.13",
        resolved_model="typesafe/jev-1.13",
        status="accepted",
        decision='{"harbor_name":"parent"}',
        cost_usd=Decimal("0.0002"),
        report_digest="sha256:" + "4" * 64,
    )
    session.add(run)
    await session.flush()
    for axis, key in (("domain", domain), ("capability", capability)):
        session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version=run.taxonomy_version,
                axis=axis,
                term_key=key,
                classification_id=run.classification_id,
                confidence=0.99,
                is_primary=True,
            )
        )
    await session.flush()


async def _model_groups(session, benchmark, tasks, models, newest: int):
    """Save one model group per model over every task, through the definition writer;
    each admits task versions 1 to *newest*."""
    owner = ModelGroupOwner(
        benchmark.benchmark_id,
        Principal(user_id=OWNER, role=Role.CONTRIBUTOR),
        benchmark,
    )
    context = await model_group_context(session, owner)
    settings = await read_model_settings(session, context)
    context = await write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=settings.version,
            task_ids=[task.task_id for task in tasks],
            groups=[
                LeaderboardModelGroupDefinition(
                    group_id=uuid4(),
                    name=model,
                    model_provider="openai",
                    model_name=model,
                    reasoning_effort="high",
                    task_version_from=1,
                    task_version_to=newest,
                    harness_versions={"codex": ["1.0.0"]},
                )
                for model in models
            ],
        ),
    )
    return context.row


async def _labelled(session, newest: int = 1, unrun: dict | None = None):
    """A published, listed benchmark of labelled tasks with one round per model; a
    model never runs the task indices *unrun* gives it."""
    plan = [(d, j % 2) for d, size in enumerate(SIZES) for j in range(size)]
    rewards = {
        model: tuple(
            None if index in (unrun or {}).get(model, ()) else reward(d, c)
            for index, (d, c) in enumerate(plan)
        )
        for model, reward in MODELS.items()
    }
    benchmark, tasks, _ = await _scored(session, rewards)
    for task, (d, c) in zip(tasks, plan, strict=True):
        await _label(session, task, DOMAINS[d], CAPABILITIES[c])
    await drain_score_queue(session)
    settings = await _model_groups(session, benchmark, tasks, list(rewards), newest)
    await drain_score_queue(session)
    await set_published(
        session,
        Principal(user_id=ADMIN, role=Role.ADMIN),
        benchmark.benchmark_id,
        published=True,
    )
    # Publishing queues each member family. Drain that commit before a test writes
    # projected metrics or marks the boards for its own change.
    await drain_score_queue(session)
    listing = PublicBenchmark(
        benchmark_id=benchmark.benchmark_id, settings_id=settings.id, listed_by=ADMIN
    )
    session.add(listing)
    await session.flush()
    return listing, benchmark, tasks


async def _signed_out_page(session, listing) -> dict[str, dict]:
    """The parts `publicBenchmark.page` selects for a signed-out visitor: the listing's
    every part but `runs:*` and `bytask:*` (the AST `handler.test.ts` in Zero pins)."""
    rows = await session.execute(
        sa.select(PublicBenchmarkPart.part, PublicBenchmarkPart.content)
        .where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part.not_like("runs:%"),
            PublicBenchmarkPart.part.not_like("bytask:%"),
        )
        .execution_options(populate_existing=True)
    )
    return dict(rows.tuples().all())


async def _second_round(session, benchmark, slots, *, draft: bool = False):
    """A second round of model-a over *slots*, all scored 0, and the draft revision's
    Harbor digest when the first slot runs one."""
    group = await _group(session, benchmark, slots)
    revision = await _slot_revision(session, group, slots[0]) if draft else None
    jobs = []
    for index, task in enumerate(slots):
        jobs.append(
            await _trial(
                session,
                group,
                task,
                reward=0.0,
                digest=revision if index == 0 else None,
                finished_at=FINISHED + timedelta(hours=1, minutes=index),
            )
        )
    return revision, jobs


async def _going_run(session, benchmark, task):
    """A run on *task* with one job still running, slotted as finalizing records it."""
    group = await _group(session, benchmark, [task])
    job, _ = await _trial(session, group, task, model="model-g", reward=None)
    job.status = RunStatus.RUNNING
    await _slot(session, group, task, job)
    await session.flush()
    return job


async def _startup(session, monkeypatch, step=None) -> set:
    """The owners a start-up step asks a listing pass for, by default the control
    worker's (`ask_unsourced_listings`)."""
    asked: set = set()
    real = public_benchmarks.request_rebuilds

    def record(target, owners, **kwargs):
        """Note the ask, then make it."""
        owners = list(owners)
        asked.update(owners)
        real(target, owners, **kwargs)

    monkeypatch.setattr(public_benchmarks, "request_rebuilds", record)
    await (step or public_benchmarks.ask_unsourced_listings)(_sessions(session))
    return asked


async def _pass(session, listing, benchmark) -> None:
    """A test's settled state: project the scores as their commit would, rebuild the
    benchmark's marked boards, then refresh its listing."""
    # The test never commits, so the pass's first commit would project its scores, and
    # that commit builds the setups, which then miss the marks those scores make.
    await project_pending(session)
    # That commit would drop the lock-stage records, so the next pass begins with none.
    # Review (the rebuild's stages go unrecorded) does not hold: the rebuild and refresh
    # run on their own worker sessions, which record their own stages.
    forget_for_harness(session)
    await rebuild_owner(_sessions(session), "benchmark", benchmark.benchmark_id)
    await refresh_listed(_sessions(session), benchmark.benchmark_id)
    await session.refresh(listing)
