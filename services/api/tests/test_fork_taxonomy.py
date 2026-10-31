"""A task derived from a labelled task carries its labels with no classifier call."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from taxonomy_support import label_task, task_labels

from ge_api.db.tables import (
    Task,
    TaskTaxonomyClassificationRun,
    TaskTaxonomyRegistryTerm,
)
from ge_api.services.bundles import ingest_bundle
from ge_api.services.fork_taxonomy_backfill import backfill_fork_taxonomy
from ge_api.services.forks import fork_task
from ge_api.testing import as_user, write_bundle
from ge_core.models.task import TaskVisibility
from ge_core.ports.identity import Principal, Role
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

CONTRIBUTOR = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
OLDER_CLASSIFIER = "openrouter-jev-1.13+structured-fallback-v1"


async def _parent(session, storage, tmp_path: Path, name: str = "parent") -> Task:
    """An indexed task with no labels yet."""
    result = await ingest_bundle(
        session,
        storage,
        CONTRIBUTOR,
        write_bundle(tmp_path / name, name=f"acme/{name}"),
        layered=True,
    )
    return result.task


async def _fork(session, storage, parent: Task, name: str = "fork") -> Task:
    """A one-step fork of `parent`."""
    return (await fork_task(session, storage, CONTRIBUTOR, parent, name=name)).task


async def _runs(session, task: Task) -> list[TaskTaxonomyClassificationRun]:
    """Every classification run recorded against `task`."""
    return list(
        await session.scalars(
            sa.select(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.task_id == task.task_id
            )
        )
    )


async def test_a_fork_carries_its_parents_labels_and_scalars(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The table renders the scalars, so labels without them would still read blank."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent)

    fork = await _fork(session, bundle_storage, parent)

    assert await task_labels(session, fork.task_id) == await task_labels(
        session, parent.task_id
    )
    assert fork.domain == "Finance & Accounting"
    assert fork.category == "Data Analysis & Modeling"


async def test_a_fork_records_the_copy_as_its_own_free_run(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """The composite FK needs a run of the fork's own, and a copy costs nothing."""
    parent = await _parent(session, bundle_storage, tmp_path)
    source = await label_task(
        session, parent, fallback_reason="low_confidence_best_guess"
    )

    fork = await _fork(session, bundle_storage, parent)

    [run] = await _runs(session, fork)
    assert run.classification_id != source.classification_id
    assert run.status == "accepted"
    assert run.cost_usd == 0
    assert run.rollout_operation_id is None
    for field in (
        "evidence_digest",
        "taxonomy_version",
        "classifier_version",
        "provider",
        "requested_model",
        "resolved_model",
        "fallback_reason",
        "decision",
        "report_digest",
    ):
        assert getattr(run, field) == getattr(source, field), field


async def test_a_fork_of_an_older_classifiers_answer_keeps_that_version(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Stamping the current version would launder an old answer into backfill reuse."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent, classifier_version=OLDER_CLASSIFIER)

    fork = await _fork(session, bundle_storage, parent)

    [run] = await _runs(session, fork)
    assert run.classifier_version == OLDER_CLASSIFIER
    assert await task_labels(session, fork.task_id)


async def test_a_fork_copies_the_answer_in_force_not_the_newest_attempt(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A failed correction leaves a newer unresolved run beside the labels in force."""
    parent = await _parent(session, bundle_storage, tmp_path)
    source = await label_task(session, parent)
    session.add(
        TaskTaxonomyClassificationRun(
            task_id=parent.task_id,
            evidence_digest=source.evidence_digest,
            taxonomy_version=source.taxonomy_version,
            classifier_version=source.classifier_version,
            provider=source.provider,
            requested_model=source.requested_model,
            resolved_model=None,
            status="unresolved",
            decision='{"failed":true}',
            cost_usd=None,
            report_digest="sha256:" + "5" * 64,
        )
    )
    await session.flush()

    fork = await _fork(session, bundle_storage, parent)

    [run] = await _runs(session, fork)
    assert run.status == "accepted"
    assert run.decision == source.decision
    assert run.report_digest == source.report_digest


async def test_a_fork_of_an_unlabelled_parent_keeps_what_its_bundle_says(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """With nothing to inherit, the fork adds no run and keeps its bundle's scalars."""
    parent = await _parent(session, bundle_storage, tmp_path)

    fork = await _fork(session, bundle_storage, parent)

    assert await task_labels(session, fork.task_id) == set()
    assert await _runs(session, fork) == []
    assert fork.domain == parent.domain


async def test_a_fork_keeps_an_accepted_low_confidence_best_guess(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Over half the corpus carries one, so losing them would blank most forks."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(
        session,
        parent,
        fallback_reason="low_confidence_best_guess",
        primary_confidence=0.4,
    )

    fork = await _fork(session, bundle_storage, parent)

    assert await task_labels(session, fork.task_id) == await task_labels(
        session, parent.task_id
    )
    assert fork.domain == "Finance & Accounting"


async def test_labels_under_an_older_registry_are_not_inherited(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Terms from a retired registry version may no longer exist in today's."""
    session.add_all(
        TaskTaxonomyRegistryTerm(
            taxonomy_version="v0",
            axis=axis,
            term_key=key,
            label=key,
            definition="retired",
            sort_order=0,
        )
        for axis, key in (
            ("domain", "finance_accounting"),
            ("capability", "data_analysis_modeling"),
            ("capability", "analysis_reasoning"),
        )
    )
    await session.flush()
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent, taxonomy_version="v0")

    fork = await _fork(session, bundle_storage, parent)

    assert await task_labels(session, fork.task_id) == set()
    assert await _runs(session, fork) == []


async def test_labels_that_no_longer_validate_never_block_a_fork(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A secondary under today's bar is refused, and the fork still lands unlabelled."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent, secondary_confidence=0.5)

    fork = await _fork(session, bundle_storage, parent)

    assert fork.forked_from_digest == parent.digest
    assert await task_labels(session, fork.task_id) == set()
    assert await _runs(session, fork) == []


async def test_a_labelled_private_fork_stays_out_of_the_public_tally(
    session, client, users, bundle_storage, tmp_path: Path
) -> None:
    """Sector counts are a statement about the shared corpus."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent)
    parent.visibility = TaskVisibility.BENCHMARK
    await session.flush()

    fork = await _fork(session, bundle_storage, parent)

    assert fork.domain == parent.domain
    assert fork.visibility is TaskVisibility.PRIVATE
    facets = await client.get(
        "/tasks/facets", params={"field": "domain"}, headers=as_user(users["reviewer"])
    )
    assert facets.status_code == 200, facets.text
    tally = {entry["value"]: entry["count"] for entry in facets.json()["values"]}
    assert tally == {"Finance & Accounting": 1}


async def _legacy_fork(session, storage, tmp_path: Path, name: str, **label) -> Task:
    """A fork made before inheritance: forked unlabelled, its parent labelled later."""
    parent = await _parent(session, storage, tmp_path, name=f"{name}-parent")
    fork = await _fork(session, storage, parent, name=f"{name}-fork")
    await label_task(session, parent, **label)
    return fork


async def test_the_backfill_dry_run_reports_without_writing(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Without `apply` the fork counts as selected and gains no labels or run."""
    fork = await _legacy_fork(session, bundle_storage, tmp_path, "dry")

    report = await backfill_fork_taxonomy(session, apply=False)

    assert (report.selected, report.skipped, report.applied) == (1, (), False)
    assert await task_labels(session, fork.task_id) == set()
    assert await _runs(session, fork) == []


async def test_the_backfill_labels_existing_forks_once(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """An older classifier's answer is reachable too: 30 live parents hold one."""
    current = await _legacy_fork(session, bundle_storage, tmp_path, "current")
    older = await _legacy_fork(
        session,
        bundle_storage,
        tmp_path,
        "older",
        classifier_version=OLDER_CLASSIFIER,
    )

    report = await backfill_fork_taxonomy(session, apply=True)

    assert (report.selected, report.skipped, report.applied) == (2, (), True)
    await session.refresh(current)
    assert current.domain == "Finance & Accounting"
    assert await task_labels(session, older.task_id)
    again = await backfill_fork_taxonomy(session, apply=True)
    assert again.selected == 0
    assert len(await _runs(session, current)) == 1


async def test_the_backfill_labels_a_version_pushed_over_an_old_fork(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A push carries no fork lineage, so its source is the version it superseded."""
    fork = await _legacy_fork(session, bundle_storage, tmp_path, "pushed")
    pushed = Task(
        org=fork.org,
        name=fork.name,
        version=2,
        digest="sha256:" + "7" * 64,
        contributor_id=fork.contributor_id,
        title="Pushed",
    )
    session.add(pushed)
    await session.flush()
    fork.superseded_by_task_id = pushed.task_id
    await session.flush()

    await backfill_fork_taxonomy(session, apply=True)
    await backfill_fork_taxonomy(session, apply=True)

    assert await task_labels(session, pushed.task_id)
    assert pushed.domain == "Finance & Accounting"


async def test_the_backfill_prefers_the_version_a_task_replaced(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A saved version has both a parent and a predecessor; the mint uses its base."""
    fork = await _legacy_fork(session, bundle_storage, tmp_path, "saved")
    await label_task(session, fork, classifier_version=OLDER_CLASSIFIER)
    saved = Task(
        org=fork.org,
        name=fork.name,
        version=2,
        digest="sha256:" + "a" * 64,
        contributor_id=fork.contributor_id,
        title="Saved",
        forked_from_digest=fork.forked_from_digest,
    )
    session.add(saved)
    await session.flush()
    fork.superseded_by_task_id = saved.task_id
    await session.flush()

    await backfill_fork_taxonomy(session, apply=True)

    [run] = await _runs(session, saved)
    assert run.classifier_version == OLDER_CLASSIFIER


async def test_the_backfill_leaves_a_family_with_no_fork_alone(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A labelled predecessor alone is no fork lineage, so nothing here is selected."""
    first = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, first)
    second = Task(
        org=first.org,
        name=first.name,
        version=2,
        digest="sha256:" + "b" * 64,
        contributor_id=first.contributor_id,
        title="Second",
    )
    session.add(second)
    await session.flush()
    first.superseded_by_task_id = second.task_id
    await session.flush()

    report = await backfill_fork_taxonomy(session, apply=True)

    assert report.selected == 0
    assert await task_labels(session, second.task_id) == set()


async def test_repeated_backfills_reach_the_end_of_a_push_chain(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A version two pushes past the fork is reached once the prior one is labelled."""
    fork = await _legacy_fork(session, bundle_storage, tmp_path, "chain")
    latest = fork
    for version, digit in ((2, "8"), (3, "9")):
        pushed = Task(
            org=fork.org,
            name=fork.name,
            version=version,
            digest="sha256:" + digit * 64,
            contributor_id=fork.contributor_id,
            title="Pushed",
        )
        session.add(pushed)
        await session.flush()
        latest.superseded_by_task_id = pushed.task_id
        await session.flush()
        latest = pushed

    for _ in range(3):
        await backfill_fork_taxonomy(session, apply=True)

    assert await task_labels(session, latest.task_id)
    assert (await backfill_fork_taxonomy(session, apply=True)).selected == 0


async def test_the_backfill_counts_a_fork_it_cannot_label(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork whose parent has no labels is reported as skipped, never dropped."""
    parent = await _parent(session, bundle_storage, tmp_path)
    fork = await _fork(session, bundle_storage, parent)

    report = await backfill_fork_taxonomy(session, apply=True)

    assert (report.selected, report.skipped) == (1, (fork.task_id,))
    assert await task_labels(session, fork.task_id) == set()


async def test_a_rerun_labels_a_fork_visited_before_its_unlabelled_parent(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """Rows are read once in id order, so a child before its parent waits a pass."""
    root = await _parent(session, bundle_storage, tmp_path)
    middle = await _fork(session, bundle_storage, root)
    child = Task(
        task_id=UUID(int=1),
        org=middle.org,
        name="child-fork",
        version=1,
        digest="sha256:" + "6" * 64,
        contributor_id=middle.contributor_id,
        title="Child",
        forked_from_digest=middle.digest,
    )
    session.add(child)
    await session.flush()
    await label_task(session, root)

    first = await backfill_fork_taxonomy(session, apply=True)
    assert child.task_id in first.skipped
    assert await task_labels(session, child.task_id) == set()

    second = await backfill_fork_taxonomy(session, apply=True)
    assert child.task_id not in second.skipped
    assert await task_labels(session, child.task_id) == await task_labels(
        session, root.task_id
    )


async def test_the_backfill_reads_only_the_current_registry(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    """A fork labelled at this registry version is finished, not selected again."""
    parent = await _parent(session, bundle_storage, tmp_path)
    await label_task(session, parent)
    fork = await _fork(session, bundle_storage, parent)

    report = await backfill_fork_taxonomy(session, apply=False)

    assert report.selected == 0
    [run] = await _runs(session, fork)
    assert run.taxonomy_version == TAXONOMY_REGISTRY.version
