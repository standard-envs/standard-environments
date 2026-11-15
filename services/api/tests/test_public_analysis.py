"""The public `analysis` part holds the sector figures of the stranger's pool and
nothing a stranger cannot see, and is rewritten only when its source moves."""

from __future__ import annotations

import dataclasses
import json
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_analyze_board import _scored
from test_custom_benchmark_rounds_api import (
    ADMIN,
    FINISHED,
    OWNER,
    STRANGER,
    _digest,
    _group,
    _slot_revision,
    _trial,
)
from test_public_benchmarks import _listed, _parts, _refresh, _second_run, _settle
from test_score_projection import _sessions
from test_watched_groups import _slot

from ge_api.db.tables import (
    AnalyzeModelStats,
    CustomBenchmarkTask,
    DraftRevision,
    DraftRevisionRun,
    PublicBenchmark,
    PublicBenchmarkPart,
    RunGroup,
    Task,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
)
from ge_api.leaderboard_model_schemas import (
    LeaderboardModelGroupDefinition,
    LeaderboardModelSettingsWrite,
)
from ge_api.services import analyze_parts, analyze_stats, public_benchmarks
from ge_api.services.analyze_rebuild import rebuild_owner
from ge_api.services.analyze_stats import BoardSource, _document, _group_windows
from ge_api.services.benchmark_publishing import set_published
from ge_api.services.custom_benchmark_run_scores import private_group_scope
from ge_api.services.leaderboard_model_groups import (
    ModelGroupOwner,
    model_group_context,
    read_model_settings,
    write_model_settings,
)
from ge_api.services.public_benchmarks import (
    ANALYSIS,
    LEADERBOARD,
    refresh_listed,
    refresh_listing,
)
from ge_api.services.public_benchmarks import STRANGER as PUBLIC_VIEWER
from ge_api.services.run_visibility import counted_trials
from ge_api.testing import drain_score_queue
from ge_core.harbor.attempt_outcome import ATTEMPT_OUTCOME_KEY
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.task_taxonomy import (
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TaxonomyAxis,
    TaxonomyTerm,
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
    listing = PublicBenchmark(
        benchmark_id=benchmark.benchmark_id, settings_id=settings.id, listed_by=ADMIN
    )
    session.add(listing)
    await session.flush()
    return listing, benchmark, tasks


async def _signed_out_page(session, listing) -> dict[str, dict]:
    """The parts `publicBenchmark.page` selects for a signed-out visitor: the listing's
    every part but `runs:*` (the AST `services/zero/tests/handler.test.ts` pins)."""
    rows = await session.execute(
        sa.select(PublicBenchmarkPart.part, PublicBenchmarkPart.content)
        .where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part.not_like("runs:%"),
        )
        .execution_options(populate_existing=True)
    )
    return dict(rows.tuples().all())


async def _owner_sectors(session, listing) -> dict:
    """The sector section of the owner's stored board for the listed setup."""
    board = await session.scalar(
        sa.select(AnalyzeModelStats.board_id)
        .where(AnalyzeModelStats.settings_id == listing.settings_id)
        .execution_options(populate_existing=True)
    )
    return (await analyze_parts.read_documents(session, [board]))[board]["sectors"]


async def _member_labels(session, listing):
    """The `LABELS` rows a refresh of *listing* takes from its members."""
    members = await public_benchmarks._members(session, listing.benchmark_id)
    chunks = public_benchmarks._chunks(members)
    _, reads = await public_benchmarks._task_documents(session, chunks)
    return public_benchmarks._member_labels(reads)


def _sectors_counting(monkeypatch) -> list[int]:
    """Count the refresh's calls to `public_sectors`, its sector work; an owner board
    a test's scores rebuild runs `board_sectors` too, so that is not what is counted."""
    calls: list[int] = []
    real = public_benchmarks.public_sectors

    async def counted(*args, **kwargs):
        """Record the call, then do the sector work."""
        calls.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(public_benchmarks, "public_sectors", counted)
    return calls


async def test_a_signed_out_page_read_returns_the_analysis_part(session, users):
    """Domains with their task counts, the pairs of five or more tasks with a mean per
    model, the models in leaderboard order and the wording of each term used."""
    listing, *_ = await _labelled(session)
    await _refresh(session, listing)
    page = await _signed_out_page(session, listing)
    analysis = page[ANALYSIS]
    assert [(d["key"], d["tasks"]) for d in analysis["domains"]] == [
        (DOMAINS[0], 12),
        (DOMAINS[1], 10),
        (DOMAINS[2], 8),
        (DOMAINS[3], 3),
    ]
    assert analysis["unlabelled"] == 0
    leaderboard = page["leaderboard"]["rows"]
    assert analysis["models"] == [
        {key: row[key] for key in ("model", "harness", "reasoning", "unfinished")}
        for row in leaderboard
    ]
    # Largest pair first, equal pairs by key; domain 2's pairs of four and domain 3's
    # are not listed.
    sixes = sorted((DOMAINS[0], CAPABILITIES[c], 6) for c in (0, 1))
    fives = sorted((DOMAINS[1], CAPABILITIES[c], 5) for c in (0, 1))
    shown = [(p["domain"], p["capability"], p["tasks"]) for p in analysis["pairs"]]
    assert shown == sixes + fives
    for pair in analysis["pairs"]:
        d, c = DOMAINS.index(pair["domain"]), CAPABILITIES.index(pair["capability"])
        assert pair["means"] == [
            {"mean": MODELS[row["model"]](d, c), "scored": pair["tasks"]}
            for row in leaderboard
        ]
    used = {
        TaxonomyAxis.DOMAIN: {d["key"] for d in analysis["domains"]},
        TaxonomyAxis.CAPABILITY: {p["capability"] for p in analysis["pairs"]},
    }
    for axis, keys in used.items():
        worded = analysis["terms"][axis.value]
        assert set(worded) == keys
        for key, term in worded.items():
            registered = TAXONOMY_REGISTRY.term(axis, key)
            assert term == {
                "label": registered.label,
                "definition": registered.definition,
            }


async def test_the_part_is_the_apps_sector_section_over_the_strangers_pool(
    session, users
):
    """`_document`'s section over the stranger's own rows, less the cells of measures
    the part never reads."""
    listing, benchmark, tasks = await _labelled(session)
    await _second_run(session, benchmark, tasks[:20], by=STRANGER, reward=0.3)
    await _settle(session)
    items = await public_benchmarks._stranger_items(session, listing)
    sectors, keys = await analyze_stats.public_sectors(
        session,
        benchmark,
        listing.settings_id,
        PUBLIC_VIEWER,
        items,
        await _member_labels(session, listing),
    )
    source = BoardSource(
        private_group_scope(benchmark.benchmark_id, benchmark.owner_id, PUBLIC_VIEWER),
        runs=True,
        counted=counted_trials(PUBLIC_VIEWER),
    )
    _, _, document, _ = await _document(
        session,
        source,
        [row for row in items if row.completed_rounds],
        [row for row in items if not row.completed_rounds],
        {"id": str(listing.settings_id), "kind": "model"},
        await _group_windows(session, listing.settings_id),
    )
    expected = document["sectors"]
    assert expected["gate"]["ok"] is True
    assert sectors == {
        **expected,
        "axes": [
            {**axis, "cells": [c for c in axis["cells"] if c["key"] == "reward"]}
            for axis in expected["axes"]
        ],
    }
    assert keys == [c["key"] for c in document["configurations"]]


async def test_an_owner_only_run_moves_no_figure(session, users):
    """The owner's board counts its owner-only run; the stranger's part does not."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before, owner = (
        await _parts(session, listing),
        await _owner_sectors(session, listing),
    )
    assert ANALYSIS in before
    group, jobs = await _second_run(session, benchmark, tasks, by=OWNER, reward=0.0)
    group.owner_only = True
    for job, trial in jobs:
        job.harbor_job_config = {"owner_only": True}
        trial.owner_only = True
    await session.flush()
    await _refresh(session, listing)
    assert await _owner_sectors(session, listing) != owner
    assert await _parts(session, listing) == before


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


async def test_a_draft_revision_run_moves_no_figure(session, users):
    """A round whose one draft-revision run completes it for the owner counts on the
    owner's board; for the stranger it lacks that task, so no figure moves."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before, owner = (
        await _parts(session, listing),
        await _owner_sectors(session, listing),
    )
    assert ANALYSIS in before
    digest, jobs = await _second_round(session, benchmark, tasks, draft=True)
    revision = await session.scalar(
        sa.select(DraftRevision.revision_id).where(
            DraftRevision.harbor_digest == digest
        )
    )
    session.add(
        DraftRevisionRun(job_id=jobs[0][0].job_id, revision_id=revision, digest=digest)
    )
    await session.flush()
    await _refresh(session, listing)
    assert await _owner_sectors(session, listing) != owner
    after = await _parts(session, listing)
    assert [after[p] for p in (ANALYSIS, LEADERBOARD)] == [
        before[p] for p in (ANALYSIS, LEADERBOARD)
    ]


async def test_a_hidden_version_moves_the_means_as_the_leaderboard_and_no_label(
    session, users
):
    """A round run partly on a member's private, relabelled newer version counts, as on
    the leaderboard, but groups by the member's own labels and carries none of v2's."""
    listing, benchmark, tasks = await _labelled(session, newest=2)
    await _refresh(session, listing)
    before, owner = (
        await _parts(session, listing),
        await _owner_sectors(session, listing),
    )
    assert ANALYSIS in before
    newer = Task(
        org=tasks[0].org,
        name=tasks[0].name,
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title=tasks[0].title,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(newer)
    await session.flush()
    await _label(session, newer, DOMAINS[3], CAPABILITIES[0])
    await _second_round(session, benchmark, [newer, *tasks[1:]])
    await _refresh(session, listing)
    # The owner's board takes v2's labels: task 0 moves from domain 0 to domain 3.
    moved = await _owner_sectors(session, listing)
    domain = next(a for a in moved["axes"] if a["axis"] == "domain")
    assert {t["key"]: t["tasks"] for t in domain["terms"]}[DOMAINS[3]] == 4
    assert moved != owner
    after = await _parts(session, listing)
    was, now = before[ANALYSIS], after[ANALYSIS]
    assert (now["domains"], now["terms"], now["unlabelled"]) == (
        was["domains"],
        was["terms"],
        was["unlabelled"],
    )
    assert [{**p, "means": None} for p in now["pairs"]] == [
        {**p, "means": None} for p in was["pairs"]
    ]
    # model-a's second round scored 0 on every task, so its means halve as its
    # leaderboard mean does; model-b's stand.
    rows = {r["model"]: r for r in after[LEADERBOARD]["rows"]}
    old = {r["model"]: r for r in before[LEADERBOARD]["rows"]}
    assert rows["model-a"]["mean_score"] == pytest.approx(
        old["model-a"]["mean_score"] / 2
    )
    assert rows["model-b"]["mean_score"] == old["model-b"]["mean_score"]
    index = [m["model"] for m in now["models"]].index("model-a")
    for new_pair, old_pair in zip(now["pairs"], was["pairs"], strict=True):
        for i, (mean, prior) in enumerate(
            zip(new_pair["means"], old_pair["means"], strict=True)
        ):
            half = round(prior["mean"] / 2, 4) if i == index else prior["mean"]
            assert mean == {"mean": half, "scored": prior["scored"]}
    assert newer.digest not in json.dumps(now)


async def test_another_accounts_run_moves_the_figures(session, users):
    """A run a stranger can see counts, as it does on the leaderboard, with no name."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    before = parts[ANALYSIS]
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _refresh(session, listing)
    # With no run going, the pass that rewrites the leaderboard part rewrites this one.
    moved = await _parts(session, listing)
    assert moved[LEADERBOARD] != parts[LEADERBOARD]
    after = moved[ANALYSIS]
    assert after["pairs"] != before["pairs"]
    assert after["domains"] == before["domains"]
    assert STRANGER not in json.dumps(after)


async def test_the_part_names_no_task_no_run_and_no_account(session, users):
    """Counts, means and registry wording only: no task, id or submitter."""
    listing, benchmark, tasks = await _labelled(session)
    group, jobs = await _second_run(session, benchmark, tasks, by=STRANGER)
    await _refresh(session, listing)
    text = json.dumps((await _parts(session, listing))[ANALYSIS])
    private = [
        STRANGER,
        OWNER,
        benchmark.name,
        str(benchmark.benchmark_id),
        str(listing.settings_id),
        str(group.group_id),
        *(str(job.job_id) for job, _ in jobs),
        *(str(trial.trial_id) for _, trial in jobs),
        *(str(task.task_id) for task in tasks),
        *(task.digest for task in tasks),
        *(task.name for task in tasks),
        *(task.title for task in tasks),
    ]
    assert [value for value in private if value in text] == []


async def test_a_board_under_the_gate_stores_no_part_and_a_second_pass_skips_it(
    session, users, monkeypatch
):
    """Two unlabelled tasks fail the gate: no part, and the pass that found it
    remembers the source, so the next one does no sector work."""
    listing, *_ = await _listed(session)
    calls = _sectors_counting(monkeypatch)
    await _refresh(session, listing)
    assert ANALYSIS not in await _parts(session, listing)
    assert len(calls) == 1
    assert await refresh_listing(session, listing) == 0
    assert len(calls) == 1


async def test_a_gate_that_fails_after_passing_removes_the_part(session, users):
    """Labels a classifier took away leave no part."""
    listing, _benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    assert ANALYSIS in await _parts(session, listing)
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id.in_([task.task_id for task in tasks])
        )
    )
    await _refresh(session, listing)
    assert ANALYSIS not in await _parts(session, listing)


async def test_an_unchanged_listing_does_no_sector_work_and_writes_nothing(
    session, users, monkeypatch
):
    """A second pass over the same source reads no stranger page and rewrites no row."""
    listing, *_ = await _labelled(session)
    calls = _sectors_counting(monkeypatch)
    assert await _refresh(session, listing) > 0
    assert len(calls) == 1
    pages: list[int] = []
    real = public_benchmarks._stranger_items

    async def counted(*args, **kwargs):
        """Record the read, then do it."""
        pages.append(1)
        return await real(*args, **kwargs)

    monkeypatch.setattr(public_benchmarks, "_stranger_items", counted)
    assert await refresh_listing(session, listing) == 0
    assert (len(calls), pages) == (1, [])


async def _going_run(session, benchmark, task):
    """A run on *task* with one job still running, slotted as finalizing records it."""
    group = await _group(session, benchmark, [task])
    job, _ = await _trial(session, group, task, model="model-g", reward=None)
    job.status = RunStatus.RUNNING
    await _slot(session, group, task, job)
    await session.flush()
    return job


async def test_an_owner_only_run_going_on_holds_no_part(session, users, monkeypatch):
    """The hold counts what the stranger counts: a run it cannot see never marks the
    owner's board at its end for the part, so it must not hold the part either."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    group = await _group(session, benchmark, [tasks[0]])
    job, trial = await _trial(session, group, tasks[0], model="model-g", reward=None)
    job.status = RunStatus.RUNNING
    group.owner_only, trial.owner_only = True, True
    job.harbor_job_config = {"owner_only": True}
    await _slot(session, group, tasks[0], job)
    await session.flush()
    calls = _sectors_counting(monkeypatch)
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=DOMAINS[3])
    )
    await _refresh(session, listing)
    assert calls == [1]


async def test_a_draft_revision_run_going_on_holds_no_part(session, users, monkeypatch):
    """A draft revision's trials count for no stranger, so its run still going holds no
    part either: a relabel rewrites the part at once."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    group = await _group(session, benchmark, [tasks[0]])
    revision = await _slot_revision(session, group, tasks[0])
    job, _ = await _trial(
        session, group, tasks[0], model="model-g", reward=None, digest=revision
    )
    job.status = RunStatus.RUNNING
    draft = await session.scalar(
        sa.select(DraftRevision.revision_id).where(
            DraftRevision.harbor_digest == revision
        )
    )
    # As launching a draft revision records the job.
    session.add(DraftRevisionRun(job_id=job.job_id, revision_id=draft, digest=revision))
    await _slot(session, group, tasks[0], job)
    await session.flush()
    calls = _sectors_counting(monkeypatch)
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=DOMAINS[3])
    )
    await _refresh(session, listing)
    assert calls == [1]


async def test_failed_attempts_count_only_tasks_a_row_sampled_and_no_mean(
    session, users
):
    """As on the app's board: a member every model only failed is in no count, and one
    model-a failed but model-b scored counts, ungraded in model-a's mean."""
    unrun = {"model-a": (0, 1), "model-b": (0,)}
    listing, benchmark, tasks = await _labelled(session, unrun=unrun)
    group = await session.scalar(
        sa.select(RunGroup).where(
            RunGroup.custom_benchmark_id == benchmark.benchmark_id
        )
    )
    for model, indices in unrun.items():
        for index in indices:
            _, trial = await _trial(
                session, group, tasks[index], model=model, reward=None, cost=0.25
            )
            # As ingest records a failed attempt; an exception alone makes it void.
            trial.harbor_payload = {
                **trial.harbor_payload,
                ATTEMPT_OUTCOME_KEY: "failed",
            }
    await session.flush()
    await _refresh(session, listing)
    part = (await _parts(session, listing))[ANALYSIS]
    assert [d["tasks"] for d in part["domains"]] == [11, 10, 8, 3]
    order = [m["model"] for m in part["models"]]
    pairs = {
        p["capability"]: (p["tasks"], dict(zip(order, p["means"], strict=True)))
        for p in part["pairs"]
        if p["domain"] == DOMAINS[0]
    }
    reward_a, reward_b = MODELS["model-a"], MODELS["model-b"]
    assert pairs == {
        CAPABILITIES[0]: (
            5,
            {
                "model-a": {"mean": reward_a(0, 0), "scored": 5},
                "model-b": {"mean": reward_b(0, 0), "scored": 5},
            },
        ),
        CAPABILITIES[1]: (
            6,
            {
                "model-a": {"mean": reward_a(0, 1), "scored": 5},
                "model-b": {"mean": reward_b(0, 1), "scored": 6},
            },
        ),
    }


async def test_a_score_landing_mid_run_moves_the_leaderboard_and_holds_the_part(
    session, users, monkeypatch
):
    """While a run on a member's family is going, a pass rewrites the leaderboard part
    and leaves the analysis part and its source alone; the run's end builds it once."""
    listing, benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    before, kept = await _parts(session, listing), listing.source_digests[ANALYSIS]
    going = await _going_run(session, benchmark, tasks[0])
    calls = _sectors_counting(monkeypatch)
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _refresh(session, listing)
    held = await _parts(session, listing)
    assert held[LEADERBOARD] != before[LEADERBOARD]
    assert (held[ANALYSIS], listing.source_digests[ANALYSIS]) == (
        before[ANALYSIS],
        kept,
    )
    assert calls == []
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _refresh(session, listing)
    after = (await _parts(session, listing))[ANALYSIS]
    assert after["pairs"] != before[ANALYSIS]["pairs"]
    assert len(calls) == 1
    assert await refresh_listing(session, listing) == 0
    assert len(calls) == 1


async def test_a_gate_failed_listing_is_held_mid_run_too(session, users, monkeypatch):
    """A remembered `none:` source counts as built, so a long run's scores on a listing
    under the gate redo no sector work."""
    listing, benchmark, tasks, _ = await _listed(session)
    await _refresh(session, listing)
    assert listing.source_digests[ANALYSIS].startswith(public_benchmarks._ABSENT)
    leaderboard = listing.source_digests[LEADERBOARD]
    await _going_run(session, benchmark, tasks[0])
    calls = _sectors_counting(monkeypatch)
    await _second_run(session, benchmark, tasks, by=STRANGER, reward=0.9)
    await _refresh(session, listing)
    assert listing.source_digests[LEADERBOARD] != leaderboard
    assert calls == []
    assert ANALYSIS not in await _parts(session, listing)


async def test_a_listing_never_built_builds_during_a_run(session, users):
    """The hold keeps a built part; a listing's first pass builds it whatever runs."""
    listing, benchmark, tasks = await _labelled(session)
    await _going_run(session, benchmark, tasks[0])
    await _refresh(session, listing)
    assert ANALYSIS in await _parts(session, listing)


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
    """The asked pass as the worker runs it: rebuild the marked boards, then refresh."""
    await rebuild_owner(_sessions(session), "benchmark", benchmark.benchmark_id)
    await refresh_listed(_sessions(session), benchmark.benchmark_id)
    await session.refresh(listing)


async def test_a_gate_failed_listing_is_asked_one_pass_across_two_startups(
    session, users, monkeypatch
):
    """An unlabelled listing no pass built is asked at start-up, marking no board; its
    pass keeps the leaderboard digest and the `none:` marker, so the next asks none."""
    listing, benchmark, *_ = await _listed(session)
    assert listing.source_digests == {}
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    assert await analyze_stats.marked_owners(session) == set()
    await _pass(session, listing, benchmark)
    assert {LEADERBOARD, ANALYSIS} <= set(listing.source_digests)
    assert listing.source_digests[ANALYSIS].startswith(public_benchmarks._ABSENT)
    assert await _startup(session, monkeypatch) == set()


async def test_a_listing_on_an_older_shape_is_asked_once_and_gains_the_new_fields(
    session, users, monkeypatch
):
    """A listing stored before the per-round token split is asked once at start-up; its
    pass adds the fields with the page digest unchanged, and then nothing is asked."""
    added = (
        "input_tokens_per_round",
        "cached_tokens_per_round",
        "output_tokens_per_round",
    )
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    board = (await _parts(session, listing))[LEADERBOARD]
    for row in board["rows"]:
        for field in added:
            del row[field]
    await session.execute(
        sa.update(PublicBenchmarkPart)
        .where(
            PublicBenchmarkPart.listing_id == listing.listing_id,
            PublicBenchmarkPart.part == LEADERBOARD,
        )
        .values(content=board, digest=public_benchmarks._digest(board))
    )
    # A listing's digests as every pass wrote them before the shape key existed.
    listing.source_digests = {
        part: source
        for part, source in listing.source_digests.items()
        if part != public_benchmarks.SHAPE
    }
    page = listing.source_digests[LEADERBOARD]
    await session.flush()
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    await _pass(session, listing, benchmark)
    rows = (await _parts(session, listing))[LEADERBOARD]["rows"]
    assert rows and all(set(added) <= set(row) for row in rows)
    assert listing.source_digests[LEADERBOARD] == page
    assert await _startup(session, monkeypatch) == set()
    assert await _refresh(session, listing) == 0


async def test_a_listing_on_an_older_shape_mid_run_keeps_its_held_analysis(
    session, users, monkeypatch
):
    """Mid-run, an older-shape listing's pass holds its analysis and records no shape;
    a repeat ask writes nothing; the run's end rebuilds it and records the shape."""
    listing, benchmark, tasks = await _labelled(session)
    await _pass(session, listing, benchmark)
    built, kept = await _parts(session, listing), listing.source_digests[ANALYSIS]
    going = await _going_run(session, benchmark, tasks[0])
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=DOMAINS[3])
    )
    listing.source_digests = {
        part: source
        for part, source in listing.source_digests.items()
        if part != public_benchmarks.SHAPE
    }
    await session.flush()
    await _pass(session, listing, benchmark)
    held = await _parts(session, listing)
    assert (held[ANALYSIS], listing.source_digests[ANALYSIS]) == (built[ANALYSIS], kept)
    assert public_benchmarks.SHAPE not in listing.source_digests
    digests = dict(listing.source_digests)
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    assert await _refresh(session, listing) == 0
    assert await _parts(session, listing) == held
    assert listing.source_digests == digests
    going.status = RunStatus.SUCCEEDED
    await session.flush()
    await _pass(session, listing, benchmark)
    assert (await _parts(session, listing))[ANALYSIS] != built[ANALYSIS]
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert await _refresh(session, listing) == 0
    assert await _startup(session, monkeypatch) == set()


@pytest.mark.parametrize(
    ("dropped", "stored"),
    [(LEADERBOARD, None), (public_benchmarks.SHAPE, None), (None, "older-shape")],
)
async def test_only_the_control_start_asks_an_owed_listing_pass(
    session, users, monkeypatch, dropped, stored
):
    """A listing missing a `SOURCED` digest or the shape, or on an older shape, is asked
    by the control worker's start alone; once its pass records them, nothing is."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    digests = {k: v for k, v in listing.source_digests.items() if k != dropped}
    if stored:
        digests[public_benchmarks.SHAPE] = stored
    listing.source_digests = digests
    await session.flush()
    step = analyze_stats.backfill_board_sections
    assert await _startup(session, monkeypatch, step) == set()
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    await _pass(session, listing, benchmark)
    assert listing.source_digests[public_benchmarks.SHAPE] == (
        public_benchmarks._SHAPE_DIGEST
    )
    assert LEADERBOARD in listing.source_digests
    assert await _startup(session, monkeypatch) == set()


async def test_a_listing_on_the_current_shape_is_never_asked(
    session, users, monkeypatch
):
    """A pass records the current shape, so a start-up after it asks no pass."""
    listing, benchmark, _ = await _labelled(session)
    await _pass(session, listing, benchmark)
    assert listing.source_digests[public_benchmarks.SHAPE]
    assert await _startup(session, monkeypatch) == set()


async def test_a_listing_asked_mid_run_builds_once_then_holds(
    session, users, monkeypatch
):
    """A listing asked at start-up mid-run builds its part from the scores so far, then
    holds a relabel; a start-up asks no listing that holds its digests."""
    listing, benchmark, tasks = await _labelled(session)
    await _going_run(session, benchmark, tasks[0])
    assert await _startup(session, monkeypatch) == {
        ("benchmark", benchmark.benchmark_id)
    }
    await _pass(session, listing, benchmark)
    built, kept = await _parts(session, listing), listing.source_digests[ANALYSIS]
    assert ANALYSIS in built
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=DOMAINS[3])
    )
    await _pass(session, listing, benchmark)
    held = await _parts(session, listing)
    assert (held[ANALYSIS], listing.source_digests[ANALYSIS]) == (built[ANALYSIS], kept)
    assert await _startup(session, monkeypatch) == set()


async def test_a_doubled_family_takes_its_newest_member_versions_labels(session, users):
    """Two readable member versions of one family with other labels: the newer one's
    labels drive the part, as the task list shows that version."""
    listing, benchmark, tasks = await _labelled(session)
    newer = Task(
        org=tasks[0].org,
        name=tasks[0].name,
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=OWNER,
        title=tasks[0].title,
    )
    session.add(newer)
    await session.flush()
    await _label(session, newer, DOMAINS[3], CAPABILITIES[0])
    session.add(
        CustomBenchmarkTask(
            benchmark_id=benchmark.benchmark_id,
            ordinal=len(tasks),
            task_id=newer.task_id,
            task_digest=newer.digest,
        )
    )
    await session.flush()
    await _refresh(session, listing)
    part = (await _parts(session, listing))[ANALYSIS]
    assert [d["tasks"] for d in part["domains"]] == [11, 10, 8, 4]


async def test_a_task_with_only_a_legacy_label_counts_as_unlabelled(session, users):
    """The task list shows a label written before the registry; the part, which groups
    by registry keys, counts that task as unlabelled."""
    listing, _benchmark, tasks = await _labelled(session)
    await session.execute(
        sa.delete(TaskTaxonomyAssignment).where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id
        )
    )
    tasks[0].domain, tasks[0].category = "Legacy domain", "Legacy work"
    await session.flush()
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    shown = {t["name"]: t["domain"] for t in parts["tasks:0"]["tasks"]}
    assert shown[tasks[0].name] == "Legacy domain"
    assert parts[ANALYSIS]["unlabelled"] == 1
    assert [d["tasks"] for d in parts[ANALYSIS]["domains"]] == [11, 10, 8, 3]


def test_a_model_scored_on_part_of_a_pair_carries_its_scored_count(monkeypatch):
    """Each mean comes with `scored`, the pair's tasks it has a reward for, from the
    same cell's `n_tasks`, and a model with no cell in the pair gets null."""
    monkeypatch.setattr(
        public_benchmarks,
        "_public_row",
        lambda row: SimpleNamespace(
            model=row, harness="codex", reasoning="high", unfinished=False
        ),
    )
    domain = {"key": DOMAINS[0], "tasks": 6}
    sectors = {
        "axes": [{"axis": "domain", "terms": [domain], "unlabelled": 0}],
        "cross": [
            {
                "domain": DOMAINS[0],
                "capability": CAPABILITIES[0],
                "tasks": 6,
                "cells": [{"config": "a", "mean": 0.123456, "n_tasks": 4}],
            }
        ],
    }
    analysis = public_benchmarks._analysis(sectors, ["a", "b"], ["model-a", "model-b"])
    assert analysis is not None
    assert [m.model_dump() if m else None for m in analysis.pairs[0].means] == [
        {"mean": 0.1235, "scored": 4},
        None,
    ]


async def test_a_relabelled_task_rewrites_the_part(session, users):
    """A relabel leaves the leaderboard's source unchanged, so the part's own source
    carries the labels."""
    listing, _benchmark, tasks = await _labelled(session)
    await _refresh(session, listing)
    await session.execute(
        sa.update(TaskTaxonomyAssignment)
        .where(
            TaskTaxonomyAssignment.task_id == tasks[0].task_id,
            TaskTaxonomyAssignment.axis == "domain",
        )
        .values(term_key=DOMAINS[3])
    )
    await _refresh(session, listing)
    after = (await _parts(session, listing))[ANALYSIS]
    assert [d["tasks"] for d in after["domains"]] == [11, 10, 8, 4]


async def test_a_wording_change_in_the_registry_rewrites_the_part(
    session, users, monkeypatch
):
    """The part carries each term's label and definition, so new wording rewrites it."""
    listing, *_ = await _labelled(session)
    await _refresh(session, listing)
    terms = tuple(
        dataclasses.replace(term, definition=term.definition + " (revised)")
        for term in TAXONOMY_REGISTRY.terms
    )
    monkeypatch.setattr(
        public_benchmarks,
        "TAXONOMY_REGISTRY",
        dataclasses.replace(TAXONOMY_REGISTRY, terms=terms),
    )
    assert await refresh_listing(session, listing) == 1
    analysis = (await _parts(session, listing))[ANALYSIS]
    assert all(
        term["definition"].endswith("(revised)")
        for worded in analysis["terms"].values()
        for term in worded.values()
    )


async def test_a_part_deleted_under_a_remembered_source_is_rebuilt(session, users):
    """A source digest stands only while its part is stored."""
    listing, *_ = await _labelled(session)
    await _refresh(session, listing)
    await session.execute(
        sa.delete(PublicBenchmarkPart).where(PublicBenchmarkPart.part == ANALYSIS)
    )
    assert await refresh_listing(session, listing) == 1
    assert ANALYSIS in await _parts(session, listing)


def test_a_key_on_both_axes_keeps_each_axis_wording(monkeypatch):
    """The registry keeps a key unique only within its axis, so `terms` has one map
    per axis and a domain and capability sharing a key keep their own wording."""
    monkeypatch.setattr(
        public_benchmarks,
        "_public_row",
        lambda row: SimpleNamespace(
            model=row, harness="codex", reasoning="high", unfinished=False
        ),
    )
    shared = [
        TaxonomyTerm("shared", "Shared domain", "The domain.", TaxonomyAxis.DOMAIN, 0),
        TaxonomyTerm(
            "shared", "Shared skill", "The skill.", TaxonomyAxis.CAPABILITY, 0
        ),
    ]
    monkeypatch.setattr(
        public_benchmarks,
        "TAXONOMY_REGISTRY",
        dataclasses.replace(TAXONOMY_REGISTRY, terms=tuple(shared)),
    )
    sectors = {
        "axes": [
            {
                "axis": "domain",
                "terms": [{"key": "shared", "tasks": 5}],
                "unlabelled": 0,
            }
        ],
        "cross": [
            {"domain": "shared", "capability": "shared", "tasks": 5, "cells": []}
        ],
    }
    analysis = public_benchmarks._analysis(sectors, ["a"], ["model-a"])
    assert analysis is not None
    assert analysis.terms.model_dump() == {
        "domain": {"shared": {"label": "Shared domain", "definition": "The domain."}},
        "capability": {"shared": {"label": "Shared skill", "definition": "The skill."}},
    }


async def test_a_label_key_the_registry_lacks_still_writes_the_leaderboard(
    session, users, monkeypatch
):
    """A stored label row whose key the code's registry no longer carries is its own
    label, so the listing's pass still writes the leaderboard and the part."""
    listing, *_ = await _labelled(session)
    monkeypatch.setattr(
        public_benchmarks,
        "TAXONOMY_REGISTRY",
        dataclasses.replace(
            TAXONOMY_REGISTRY,
            terms=tuple(t for t in TAXONOMY_REGISTRY.terms if t.key != DOMAINS[0]),
        ),
    )
    await _refresh(session, listing)
    parts = await _parts(session, listing)
    assert LEADERBOARD in parts
    assert parts[ANALYSIS]["terms"]["domain"][DOMAINS[0]] == {
        "label": DOMAINS[0],
        "definition": "",
    }
