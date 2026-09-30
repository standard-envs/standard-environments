"""Category B constraints actually reject bad data.

SPEC 7.1's claim about the half of the schema we own is that it gets "ordinary
normalized columns with real foreign keys, constraints, and enums". This file is
what makes that a fact rather than a description: every constraint below is
exercised by writing something that should be impossible and asserting the
database refuses.

That matters more than it sounds. A CHECK constraint nobody has ever tripped is
indistinguishable from one that was never created, and rl-studio's
`world_settings` blob accepted anything at all -- which is how ~40 booleans and
a dozen embedded config systems accumulated in one column without a single
write ever failing.

Each test rolls its own savepoint, because a failed statement poisons the
enclosing transaction in Postgres and the fixture's outer transaction has to
survive to the next test.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import (
    CalibrationSummary,
    CatalogApp,
    Contributor,
    CostAttribution,
    DatasetPipelineDefinition,
    GtGrade,
    Identity,
    LedgerEntry,
    Listing,
    McpIntake,
    RegistryComponent,
    Rfq,
    Task,
    TaskTaxonomyAlias,
    TaskTaxonomyAssignment,
    TaskTaxonomyClassificationRun,
    TaskTaxonomyRegistryTerm,
    TaskTaxonomySuggestion,
    TaskTaxonomyTerm,
    Trial,
    TrialReward,
)
from ge_api.services.controlled_taxonomy import (
    ControlledTaxonomyReportInvalid,
    persist_controlled_taxonomy,
)
from ge_core.models.catalog import ComponentKind, McpTransport, SecurityReviewState
from ge_core.models.market import CredentialSource, LedgerEntryKind, LicenseKind
from ge_core.models.trial import CostMeasurementSource
from ge_core.ports.identity import Role
from ge_core.task_taxonomy import (
    TAXONOMY_CLASSIFIER_VERSION,
    TAXONOMY_REGISTRY,
    TaxonomyAxis,
)


@asynccontextmanager
async def rejects(session, *, match: str | None = None):
    """Assert the enclosed writes are refused by the database.

    A savepoint rather than a bare try/except: in Postgres a failed statement
    aborts the transaction, and without rolling back to a savepoint every
    subsequent query in the test -- and in the fixture teardown -- fails with
    "current transaction is aborted".
    """
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        if match is not None:
            assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


async def test_errored_reward_requires_nonblank_error_in_database(session) -> None:
    trial = Trial(
        trial_id=uuid4(),
        trial_name="blank-error-probe",
        task_name="acme/probe",
        agent_name="nop",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()

    async with rejects(session, match="outcome_shape"):
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="judged",
                value=None,
                status="errored",
                error="   ",
                kind="llm",
            )
        )


# --------------------------------------------------------------------------
# foreign keys -- the thing jsonb cannot give you
# --------------------------------------------------------------------------


async def test_task_requires_a_real_contributor(session, users) -> None:
    async with rejects(session, match="foreign key"):
        session.add(
            Task(
                org="acme",
                name="ghost",
                version=1,
                digest="sha256:" + "a" * 64,
                contributor_id="nobody",
                title="Ghost",
                domain="office",
            )
        )


async def test_pipeline_definition_accepts_digest_only_authority(session) -> None:
    definition_id = uuid4()
    definition = DatasetPipelineDefinition(
        definition_id=definition_id,
        catalog_dataset_id=f"example/{definition_id}",
        dataset_root="example",
        tasks_path="example/tasks",
        manifest_path="example/tasks/dataset.toml",
        task_index_path="example/task-index.json",
        source_id="example/source",
        source_revision="release-1",
        family="example",
        readiness="runnable",
        task_count=1,
        adapter_name="catalog-adoption",
        adapter_version="1",
        mapping_digest="sha256:" + "a" * 64,
        catalog_commit=None,
        catalog_digest="sha256:" + "b" * 64,
        plugin_commit=None,
        blocked_reasons=[],
    )
    session.add(definition)

    await session.flush()

    assert definition.catalog_commit is None
    assert definition.plugin_commit is None


async def test_task_taxonomy_is_nullable_and_namespaces_are_independent(
    session, users
) -> None:
    task = Task(
        org="example",
        name=f"missing-taxonomy-{uuid4()}",
        version=1,
        digest="sha256:" + "1" * 64,
        contributor_id=users["admin"],
        title="Missing taxonomy",
        domain=None,
        category=None,
    )
    session.add(task)
    session.add_all(
        [
            TaskTaxonomyTerm(
                kind="domain", normalized_key="research", canonical_label="Research"
            ),
            TaskTaxonomyTerm(
                kind="category", normalized_key="research", canonical_label="Research"
            ),
        ]
    )

    await session.flush()

    assert task.domain is None
    assert task.category is None


async def test_controlled_taxonomy_publication_is_atomic_with_legacy_projection(
    session, users
) -> None:
    task = Task(
        org="example",
        name=f"controlled-taxonomy-{uuid4()}",
        version=1,
        digest="sha256:" + "2" * 64,
        contributor_id=users["admin"],
        title="Controlled taxonomy",
    )
    session.add(task)
    await session.flush()
    report = {
        "format_version": "ge.task-taxonomy-classification/v1",
        "taxonomy_version": "v1",
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "tasks": [
            {
                "harbor_name": f"{task.org}/{task.name}",
                "source_task_id": task.name,
                "evidence_digest": "sha256:" + "3" * 64,
                "provider": "openrouter",
                "requested_model": "typesafe/jev-1.13",
                "resolved_model": "typesafe/jev-1.13",
                "fallback_reason": None,
                "assignments": [
                    {
                        "axis": "domain",
                        "key": "business_operations",
                        "confidence": 0.98,
                        "primary": True,
                    },
                    {
                        "axis": "capability",
                        "key": "workflow_execution",
                        "confidence": 0.97,
                        "primary": True,
                    },
                    {
                        "axis": "environment",
                        "key": "web_browser",
                        "confidence": 0.96,
                        "primary": False,
                    },
                ],
            }
        ],
    }

    await persist_controlled_taxonomy(
        session,
        tasks=[(f"{task.org}/{task.name}", task)],
        report=report,
        report_digest="sha256:" + "4" * 64,
    )

    assignments = (
        await session.scalars(
            sa.select(TaskTaxonomyAssignment).where(
                TaskTaxonomyAssignment.task_id == task.task_id
            )
        )
    ).all()
    assert {(item.axis, item.term_key) for item in assignments} == {
        ("domain", "business_operations"),
        ("capability", "workflow_execution"),
        ("environment", "web_browser"),
    }
    assert task.domain == "Business & Operations"
    assert task.category == "Workflow Execution"


async def _largest_filter_bind_count(session, users, count: int) -> int:
    """Persist `count` tasks and return the most binds any non-INSERT statement took."""
    tasks = [
        Task(
            org="example",
            name=f"bind-{count}-{index}",
            version=1,
            digest=f"sha256:{count:032x}{index:032x}",
            contributor_id=users["admin"],
            title="Bind count",
        )
        for index in range(count)
    ]
    session.add_all(tasks)
    await session.flush()
    assignments = [
        {"axis": "domain", "key": "business_operations", "confidence": 0.98},
        {"axis": "capability", "key": "workflow_execution", "confidence": 0.97},
    ]
    report = {
        "format_version": "ge.task-taxonomy-classification/v1",
        "taxonomy_version": "v1",
        "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
        "tasks": [
            {
                "harbor_name": f"{task.org}/{task.name}",
                "source_task_id": task.name,
                "evidence_digest": "sha256:" + "6" * 64,
                "provider": "openrouter",
                "requested_model": "typesafe/jev-1.13",
                "resolved_model": "typesafe/jev-1.13",
                "fallback_reason": None,
                "assignments": [{**item, "primary": True} for item in assignments],
            }
            for task in tasks
        ],
    }
    binds: list[int] = []

    def record(_conn, _cursor, statement, parameters, _context, executemany):
        if not statement.lstrip().upper().startswith("INSERT"):
            binds.append(len(parameters[0] if executemany else parameters))

    connection = (await session.connection()).sync_connection
    sa.event.listen(connection, "before_cursor_execute", record)
    try:
        runs = await persist_controlled_taxonomy(
            session,
            tasks=[(f"{task.org}/{task.name}", task) for task in tasks],
            report=report,
            report_digest=f"sha256:{count:064x}",
        )
    finally:
        sa.event.remove(connection, "before_cursor_execute", record)
    assert len(runs) == count
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskTaxonomyAssignment)
            .where(TaskTaxonomyAssignment.task_id.in_([task.task_id for task in tasks]))
        )
        == 2 * count
    )
    assert binds
    return max(binds)


async def test_controlled_taxonomy_filters_any_number_of_tasks_with_one_bind(
    session, users
) -> None:
    """PR 528: an expanding IN took one bind per task, so a dataset over asyncpg's
    32,767-argument limit failed after classification was paid for."""
    assert await _largest_filter_bind_count(
        session, users, 2
    ) == await _largest_filter_bind_count(session, users, 40)


async def test_low_confidence_best_guess_publishes_only_when_flagged(
    session, users
) -> None:
    task = Task(
        org="example",
        name=f"best-guess-taxonomy-{uuid4()}",
        version=1,
        digest="sha256:" + "5" * 64,
        contributor_id=users["admin"],
        title="Best guess taxonomy",
    )
    session.add(task)
    await session.flush()

    def report(fallback_reason: str | None) -> dict[str, object]:
        return {
            "format_version": "ge.task-taxonomy-classification/v1",
            "taxonomy_version": "v1",
            "classifier_version": TAXONOMY_CLASSIFIER_VERSION,
            "tasks": [
                {
                    "harbor_name": f"{task.org}/{task.name}",
                    "source_task_id": task.name,
                    "evidence_digest": "sha256:" + "6" * 64,
                    "provider": "openrouter",
                    "requested_model": "typesafe/jev-1.13",
                    "resolved_model": "typesafe/jev-1.13",
                    "fallback_reason": fallback_reason,
                    "assignments": [
                        {
                            "axis": "domain",
                            "key": "general_cross_domain",
                            "confidence": 0.51,
                            "primary": True,
                        },
                        {
                            "axis": "capability",
                            "key": "workflow_execution",
                            "confidence": 0.97,
                            "primary": True,
                        },
                    ],
                }
            ],
        }

    with pytest.raises(ControlledTaxonomyReportInvalid):
        await persist_controlled_taxonomy(
            session,
            tasks=[(f"{task.org}/{task.name}", task)],
            report=report(None),
            report_digest="sha256:" + "7" * 64,
        )
    await persist_controlled_taxonomy(
        session,
        tasks=[(f"{task.org}/{task.name}", task)],
        report=report("low_confidence_best_guess"),
        report_digest="sha256:" + "7" * 64,
    )

    assert task.domain == "General & Cross-domain"
    assert task.category == "Workflow Execution"


async def test_task_taxonomy_rejects_an_invalid_kind(session) -> None:
    async with rejects(session, match="kind_closed"):
        session.add(
            TaskTaxonomyTerm(
                kind="sector", normalized_key="research", canonical_label="Research"
            )
        )


async def test_task_taxonomy_alias_requires_a_same_kind_term(session, users) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="domain", normalized_key="research", canonical_label="Research"
        )
    )
    await session.flush()

    async with rejects(session, match="foreign key"):
        session.add(
            TaskTaxonomyAlias(
                kind="category",
                normalized_alias="investigation",
                canonical_key="research",
                created_by=users["admin"],
            )
        )


async def test_task_taxonomy_aliases_are_unique_within_a_kind(session, users) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="domain", normalized_key="research", canonical_label="Research"
        )
    )
    await session.flush()
    session.add(
        TaskTaxonomyAlias(
            kind="domain",
            normalized_alias="investigation",
            canonical_key="research",
            created_by=users["admin"],
        )
    )
    await session.flush()

    async with rejects(session, match="duplicate key"):
        session.add(
            TaskTaxonomyAlias(
                kind="domain",
                normalized_alias="investigation",
                canonical_key="research",
                created_by=users["admin"],
            )
        )


async def test_task_taxonomy_suggestion_identity_is_unique(session) -> None:
    session.add(
        TaskTaxonomyTerm(
            kind="category", normalized_key="research", canonical_label="Research"
        )
    )
    await session.flush()
    suggestion = {
        "kind": "category",
        "catalog_dataset_id": "example/benchmark",
        "source_task_id": "task-1",
        "raw_value": "Researching",
        "normalized_value": "researching",
        "proposed_key": "research",
        "reason": "sequence_similarity:0.90",
    }
    session.add(TaskTaxonomySuggestion(**suggestion))
    await session.flush()

    async with rejects(session, match="duplicate key"):
        session.add(TaskTaxonomySuggestion(**suggestion))


async def test_controlled_taxonomy_registry_matches_core_v1(session) -> None:
    rows = (
        await session.execute(
            sa.select(TaskTaxonomyRegistryTerm).order_by(
                TaskTaxonomyRegistryTerm.axis,
                TaskTaxonomyRegistryTerm.sort_order,
            )
        )
    ).scalars()
    actual = {
        (row.taxonomy_version, row.axis, row.term_key, row.label, row.definition)
        for row in rows
    }
    expected = {
        (
            TAXONOMY_REGISTRY.version,
            term.axis.value,
            term.key,
            term.label,
            term.definition,
        )
        for term in TAXONOMY_REGISTRY.terms
    }
    assert actual == expected


async def _classification_run(
    session, users
) -> tuple[Task, TaskTaxonomyClassificationRun]:
    marker = uuid4().hex
    task = Task(
        org="example",
        name=f"controlled-taxonomy-{marker}",
        version=1,
        digest="sha256:" + marker * 2,
        contributor_id=users["admin"],
        title="Controlled taxonomy",
    )
    session.add(task)
    await session.flush()
    run = TaskTaxonomyClassificationRun(
        task_id=task.task_id,
        evidence_digest="sha256:" + "3" * 64,
        taxonomy_version=TAXONOMY_REGISTRY.version,
        classifier_version="test-v1",
        provider="test",
        requested_model="test/model",
        resolved_model="test/model",
        status="accepted",
        decision="{}",
        cost_usd=0,
        report_digest="sha256:" + "4" * 64,
    )
    session.add(run)
    await session.flush()
    return task, run


async def test_controlled_taxonomy_assignment_constraints(session, users) -> None:
    task, run = await _classification_run(session, users)
    assignment = {
        "task_id": task.task_id,
        "taxonomy_version": TAXONOMY_REGISTRY.version,
        "axis": TaxonomyAxis.DOMAIN.value,
        "classification_id": run.classification_id,
        "confidence": 0.99,
        "is_primary": True,
    }
    session.add(TaskTaxonomyAssignment(term_key="mathematics", **assignment))
    await session.flush()

    async with rejects(session, match="confidence_probability"):
        session.add(
            TaskTaxonomyAssignment(
                term_key="natural_sciences",
                **(assignment | {"confidence": 1.1, "is_primary": False}),
            )
        )
    async with rejects(session, match="primary_assignment"):
        session.add(TaskTaxonomyAssignment(term_key="natural_sciences", **assignment))


async def test_assignment_rejects_another_tasks_classification(session, users) -> None:
    task, _ = await _classification_run(session, users)
    _, other_run = await _classification_run(session, users)

    async with rejects(session, match="foreign key"):
        session.add(
            TaskTaxonomyAssignment(
                task_id=task.task_id,
                taxonomy_version=TAXONOMY_REGISTRY.version,
                axis=TaxonomyAxis.DOMAIN.value,
                term_key="mathematics",
                classification_id=other_run.classification_id,
                confidence=0.99,
                is_primary=True,
            )
        )


async def test_classification_runs_are_immutable(session, users) -> None:
    task, run = await _classification_run(session, users)

    async with rejects(session, match="append-only"):
        await session.execute(
            sa.update(TaskTaxonomyClassificationRun)
            .where(
                TaskTaxonomyClassificationRun.classification_id == run.classification_id
            )
            .values(status="unresolved")
        )

    async with rejects(session, match="append-only"):
        await session.execute(
            sa.delete(TaskTaxonomyClassificationRun).where(
                TaskTaxonomyClassificationRun.classification_id == run.classification_id
            )
        )

    assignment = TaskTaxonomyAssignment(
        task_id=task.task_id,
        taxonomy_version=TAXONOMY_REGISTRY.version,
        axis=TaxonomyAxis.DOMAIN.value,
        term_key="mathematics",
        classification_id=run.classification_id,
        confidence=0.99,
        is_primary=True,
    )
    session.add(assignment)
    await session.flush()
    await session.execute(sa.delete(Task).where(Task.task_id == task.task_id))
    await session.flush()
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskTaxonomyClassificationRun)
            .where(
                TaskTaxonomyClassificationRun.classification_id == run.classification_id
            )
        )
        == 0
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(TaskTaxonomyAssignment)
            .where(TaskTaxonomyAssignment.task_id == task.task_id)
        )
        == 0
    )


async def test_gt_grade_requires_a_real_trial(session, users) -> None:
    """The GT grade -> trial FK is what makes calibration computable at all.

    A grade pointing at nothing is a data point that silently vanishes from
    every agreement number it should have been part of.
    """
    async with rejects(session, match="foreign key"):
        session.add(
            GtGrade(
                trial_id=uuid4(),
                criterion_id="spreadsheet_totals",
                score=1.0,
                grader_id="dev-reviewer",
            )
        )


async def test_cost_attribution_requires_a_real_trial(session, users) -> None:
    async with rejects(session, match="foreign key"):
        session.add(
            CostAttribution(
                trial_id=uuid4(),
                cost_usd=1.0,
                cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
            )
        )


# --------------------------------------------------------------------------
# uniqueness
# --------------------------------------------------------------------------


async def test_a_provider_subject_maps_to_one_user(session, users) -> None:
    """`(provider, subject)` is the primary key.

    An incoming token must resolve to exactly one person; two rows for one
    subject is an account-takeover bug wearing a data-modelling hat.
    """
    session.add(Identity(provider="github", subject="12345", user_id="dev-contributor"))
    await session.flush()
    async with rejects(session, match="duplicate key"):
        session.add(Identity(provider="github", subject="12345", user_id="dev-lab"))


async def test_a_user_keeps_one_id_across_providers(session, users) -> None:
    """The other half of SPEC 1.3: many identities, one `user_id`.

    rl-studio stored the provider's subject *as* the user id, so removing the
    provider meant rewriting 17 foreign keys. Here it is two rows.
    """
    session.add_all(
        [
            Identity(provider="github", subject="gh-1", user_id="dev-contributor"),
            Identity(
                provider="oidc:example.com", subject="oidc-1", user_id="dev-contributor"
            ),
        ]
    )
    await session.flush()
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(Identity)
        .where(Identity.user_id == "dev-contributor")
    )
    assert count == 2


async def test_contributor_handles_are_unique(session, users) -> None:
    async with rejects(session, match="duplicate key"):
        session.add(Contributor(user_id="dev-lab", handle="dev-contributor"))


async def test_one_grade_per_criterion_per_grader(session, users, trial) -> None:
    """Two reviewers grading the same criterion is signal, not a conflict.

    One reviewer grading it twice is the mistake, and that is what the
    constraint catches -- inter-rater agreement stays possible.
    """
    session.add(
        GtGrade(
            trial_id=trial.trial_id,
            criterion_id="totals",
            score=1.0,
            grader_id="dev-reviewer",
        )
    )
    await session.flush()

    session.add(
        GtGrade(
            trial_id=trial.trial_id,
            criterion_id="totals",
            score=0.0,
            grader_id="dev-admin",
        )
    )
    await session.flush()

    async with rejects(session, match="duplicate key"):
        session.add(
            GtGrade(
                trial_id=trial.trial_id,
                criterion_id="totals",
                score=0.5,
                grader_id="dev-reviewer",
            )
        )


async def test_calibration_windows_are_unique_including_nulls(session, users) -> None:
    """NULLS NOT DISTINCT, or the platform-wide window is computable twice.

    A plain unique constraint treats every NULL as distinct, so the ungrouped
    rows -- `task_id IS NULL`, `contributor_id IS NULL` -- would never conflict.
    """
    start = datetime.now(UTC) - timedelta(days=7)
    end = datetime.now(UTC)
    session.add(
        CalibrationSummary(
            criterion_id="totals", window_start=start, window_end=end, n_points=10
        )
    )
    await session.flush()
    async with rejects(session, match="duplicate key"):
        session.add(
            CalibrationSummary(
                criterion_id="totals", window_start=start, window_end=end, n_points=11
            )
        )


# --------------------------------------------------------------------------
# value constraints
# --------------------------------------------------------------------------


async def test_money_cannot_be_negative(session, users, task) -> None:
    async with rejects(session, match="price_non_negative"):
        session.add(
            Listing(
                task_id=task.task_id,
                contributor_id="dev-contributor",
                title="Widget",
                price_usd_cents=-1,
                license=LicenseKind.NON_EXCLUSIVE,
            )
        )


async def test_rfq_price_band_must_be_ordered(session, users) -> None:
    async with rejects(session, match="price_band_ordered"):
        session.add(
            Rfq(
                lab_id="dev-lab",
                title="Finance tasks",
                spec_markdown="# spec",
                target_volume=50,
                price_band_min_usd_cents=50_000,
                price_band_max_usd_cents=10_000,
            )
        )


async def test_rfq_volume_must_be_positive(session, users) -> None:
    async with rejects(session, match="target_volume_positive"):
        session.add(
            Rfq(
                lab_id="dev-lab",
                title="Nothing at all",
                spec_markdown="# spec",
                target_volume=0,
                price_band_min_usd_cents=1,
                price_band_max_usd_cents=2,
            )
        )


async def test_confidence_is_a_probability(session, users, trial) -> None:
    """A grader's uncertainty is signal; a confidence of 4.0 is a bug."""
    async with rejects(session, match="confidence_range"):
        session.add(
            GtGrade(
                trial_id=trial.trial_id,
                criterion_id="totals",
                score=1.0,
                grader_id="dev-reviewer",
                confidence=4.0,
            )
        )


async def test_binary_criteria_cannot_be_scored_halfway(session, users, trial) -> None:
    """A binary criterion scored 0.5 is a grader misusing the scale.

    It would poison agreement-as-accuracy downstream, where the whole point of
    `is_binary` is that the comparison is exact.
    """
    async with rejects(session, match="binary_score_is_zero_or_one"):
        session.add(
            GtGrade(
                trial_id=trial.trial_id,
                criterion_id="totals",
                score=0.5,
                is_binary=True,
                grader_id="dev-reviewer",
            )
        )


async def test_digest_format_is_enforced_by_the_database(session, users) -> None:
    """A digest Pydantic accepts and Postgres rejects would be a task we index
    and cannot run -- so both check the same pattern."""
    async with rejects(session, match="digest_format"):
        session.add(
            Task(
                org="acme",
                name="badhash",
                version=1,
                digest="sha256:not-a-real-digest",
                contributor_id="dev-contributor",
                title="Bad",
                domain="office",
            )
        )


async def test_paid_components_must_carry_a_price(session, users) -> None:
    async with rejects(session, match="paid_component_has_price"):
        session.add(
            RegistryComponent(
                kind=ComponentKind.REWARD_FUNCTION,
                org="acme",
                name="totals",
                version="1.0.0",
                digest="sha256:" + "b" * 64,
                publisher_id="dev-contributor",
                is_paid=True,
            )
        )


async def test_a_catalog_app_component_must_name_its_app(session, users) -> None:
    async with rejects(session, match="catalog_app_has_app"):
        session.add(
            RegistryComponent(
                kind=ComponentKind.CATALOG_APP,
                org="acme",
                name="sheets",
                version="1.0.0",
                digest="sha256:" + "c" * 64,
                publisher_id="dev-contributor",
                app_id=None,
            )
        )


# --------------------------------------------------------------------------
# domain invariants expressed as constraints
# --------------------------------------------------------------------------


async def test_a_stdio_app_must_have_a_command(session, users) -> None:
    """An app that cannot be started is not a catalog entry.

    Finding that out at trial time wastes a metered run, so the database
    refuses it at submission time instead.
    """
    async with rejects(session, match="transport_has_endpoint"):
        session.add(
            CatalogApp(
                slug="sheets",
                name="Sheets",
                version="1.0",
                source_repo_url="https://example.com/sheets",
                source_commit="abc123",
                license="MIT",
                transport=McpTransport.STDIO,
                command=None,
            )
        )


async def test_a_stateful_app_must_be_able_to_dump_its_state(session, users) -> None:
    """D9's real constraint, enforced.

    A separate verifier container sees only copied artifacts, so a stateful app
    with no dump command would pass review and then fail every task that tried
    to grade it (SPEC 5.2a).
    """
    async with rejects(session, match="stateful_app_dumps_state"):
        session.add(
            CatalogApp(
                slug="crm",
                name="CRM",
                version="1.0",
                source_repo_url="https://example.com/crm",
                source_commit="abc123",
                license="Apache-2.0",
                transport=McpTransport.STDIO,
                command="crm-mcp",
                is_stateful=True,
                state_dump_command=None,
            )
        )


async def test_an_approved_intake_needs_an_image_we_built(session, users) -> None:
    """We never promote a contributor-supplied binary (SPEC 5.4)."""
    async with rejects(session, match="approved_intake_has_signed_image"):
        session.add(
            McpIntake(
                submitted_by="dev-contributor",
                repo_url="https://github.com/example/mcp",
                source_commit="deadbeef",
                scope="catalog",
                review_state=SecurityReviewState.APPROVED,
                signed_image_ref=None,
            )
        )


async def test_task_scoped_intake_must_name_its_task(session, users) -> None:
    """Stage 1 of SPEC 5.4 is legal precisely *because* the blast radius is one
    task the contributor already controls. An intake with no task has no
    boundary."""
    async with rejects(session, match="task_scoped_intake_has_task"):
        session.add(
            McpIntake(
                submitted_by="dev-contributor",
                repo_url="https://github.com/example/mcp",
                source_commit="deadbeef",
                scope="task_scoped",
                task_id=None,
            )
        )


# --------------------------------------------------------------------------
# the ledger
# --------------------------------------------------------------------------


async def _entry(**overrides) -> LedgerEntry:
    values = {
        "kind": LedgerEntryKind.PURCHASE,
        "amount_usd_cents": 10_000,
        "debit_account": "user:dev-lab",
        "credit_account": "platform:revenue",
        "transaction_id": uuid4(),
    }
    values.update(overrides)
    return LedgerEntry(**values)


async def test_ledger_entries_cannot_be_updated(session, users) -> None:
    """Append-only, enforced by a trigger.

    A rule that lives only in a docstring is a rule someone breaks with a
    one-off UPDATE during an incident. A correction is a reversing entry, which
    is the property that makes the ledger auditable at all.
    """
    entry = await _entry()
    session.add(entry)
    await session.flush()

    async with rejects(session, match="append-only"):
        await session.execute(
            sa.update(LedgerEntry)
            .where(LedgerEntry.entry_id == entry.entry_id)
            .values(amount_usd_cents=1)
        )


async def test_ledger_entries_cannot_be_deleted(session, users) -> None:
    entry = await _entry()
    session.add(entry)
    await session.flush()

    async with rejects(session, match="append-only"):
        await session.execute(
            sa.delete(LedgerEntry).where(LedgerEntry.entry_id == entry.entry_id)
        )


async def test_a_correction_is_a_reversing_entry(session, users) -> None:
    """The supported way to fix a mistake, shown working."""
    original = await _entry()
    session.add(original)
    await session.flush()

    reversal = await _entry(
        debit_account="platform:revenue",
        credit_account="user:dev-lab",
        transaction_id=original.transaction_id,
        reverses_entry_id=original.entry_id,
        memo="reversal: duplicate charge",
    )
    session.add(reversal)
    await session.flush()

    net = await session.scalar(
        sa.select(sa.func.count())
        .select_from(LedgerEntry)
        .where(LedgerEntry.transaction_id == original.transaction_id)
    )
    assert net == 2


async def test_money_cannot_move_to_itself(session, users) -> None:
    async with rejects(session, match="accounts_differ"):
        session.add(
            await _entry(debit_account="platform:fees", credit_account="platform:fees")
        )


async def test_a_ledger_reference_needs_both_halves(session, users) -> None:
    """`ref_type` without `ref_id` is a dangling pointer with a label."""
    async with rejects(session, match="ref_type_and_id_together"):
        session.add(await _entry(ref_type="listing", ref_id=None))


# --------------------------------------------------------------------------
# enums are enums
# --------------------------------------------------------------------------


async def test_role_is_a_native_enum(session) -> None:
    """Not a text column with a convention attached."""
    async with rejects(session, match="invalid input value for enum"):
        await session.execute(
            sa.text("INSERT INTO users (user_id, role) VALUES ('x', 'superadmin')")
        )


async def test_enum_labels_match_ge_core(session) -> None:
    """The database's labels come from the Python enum, so they cannot drift.

    If someone adds a `Role` member without a migration, this fails -- which is
    the whole reason `pg_enum` generates labels from the StrEnum rather than
    restating them.
    """
    labels = set(
        await session.scalars(
            sa.text(
                "SELECT e.enumlabel FROM pg_enum e "
                "JOIN pg_type t ON t.oid = e.enumtypid WHERE t.typname = 'role'"
            )
        )
    )
    assert labels == {member.value for member in Role}


# --------------------------------------------------------------------------
# fixtures local to this module
# --------------------------------------------------------------------------


@pytest.fixture
async def task(session, users) -> Task:
    task = Task(
        org="acme",
        name="widget",
        version=1,
        digest="sha256:" + "d" * 64,
        contributor_id="dev-contributor",
        title="Widget",
        domain="office",
    )
    session.add(task)
    await session.flush()
    return task


@pytest.fixture
async def trial(session, users, task):
    from ge_api.db.tables import Trial

    trial = Trial(
        trial_id=uuid4(),
        trial_name="widget__abc1234",
        task_id=task.task_id,
        task_name="acme/widget",
        agent_name="claude-code",
        submitted_by="dev-contributor",
        credential_source=CredentialSource.UNKNOWN,
        harbor_payload={},
    )
    session.add(trial)
    await session.flush()
    return trial
