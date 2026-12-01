"""Stored benchmark facets' query plans: a rebuild and a read reach member tables only
by index, on a catalog sized so Postgres would rather scan."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from dataset_reads_api_support import CURATOR, READER, _classify, _member, _publication
from sqlalchemy.ext.asyncio import AsyncSession
from test_benchmark_facets import _without_apps

from ge_core.models.task import TaskProvenance, TaskVisibility
from ge_core.task_taxonomy import TAXONOMY_REGISTRY

#: Tables the size where Postgres prefers an index lookup for one small publication.
FILLER_TASKS = 3000
_FILLER = (
    """INSERT INTO tasks (task_id, org, name, version, digest, state, contributor_id,
         title, domain, category, provenance, visibility)
       SELECT gen_random_uuid(), 'harbor', 'filler-' || g, 1,
         'sha256:' || encode(sha256(('filler-' || g)::bytea), 'hex'), 'draft',
         :contributor, 'Filler', 'office', 'office', 'benchmark_reference', 'benchmark'
       FROM generate_series(1, :count) g""",
    """INSERT INTO canonical_dataset_tasks (dataset_id, ordinal, source_task_id,
         harbor_name, bundle_path, task_id, task_digest, bundle_manifest_digest,
         step_count, verifier_environment_mode, environment_type, criterion_count,
         dimensions, app_identities)
       SELECT :dataset_id, row_number() OVER (ORDER BY name) - 1, 'up-' || name,
         'harbor/' || name, 'tasks/' || name, task_id, digest, digest, 3, 'separate',
         'docker', 2, ARRAY['correctness'], '{}'
       FROM tasks WHERE name LIKE 'filler-%'""",
    """INSERT INTO task_taxonomy_classification_runs (task_id, evidence_digest,
         taxonomy_version, classifier_version, provider, requested_model, status,
         decision, report_digest)
       SELECT task_id, digest, :version, 'test-v1', 'test', 'test/model', 'accepted',
         '{}', digest
       FROM tasks WHERE name LIKE 'filler-%'""",
    """INSERT INTO task_taxonomy_assignments (task_id, taxonomy_version, axis,
         term_key, classification_id, confidence, is_primary)
       SELECT r.task_id, r.taxonomy_version, t.axis, t.term_key, r.classification_id,
         0.9, true
       FROM task_taxonomy_classification_runs r
       JOIN tasks k ON k.task_id = r.task_id AND k.name LIKE 'filler-%'
       CROSS JOIN LATERAL (
         SELECT axis, term_key FROM task_taxonomy_registry_terms
         WHERE taxonomy_version = r.taxonomy_version
           AND axis IN ('domain', 'capability')
         ORDER BY md5(r.task_id::text || axis || term_key) LIMIT 2
       ) t
       ON CONFLICT DO NOTHING""",
)


async def _sized_catalog(session: AsyncSession) -> UUID:
    """A large classified publication, then a small one with a private member; the
    small one's id."""
    filler = await _publication(
        session, name="filler", seed="filler", task_count=FILLER_TASKS
    )
    for statement in _FILLER:
        await session.execute(
            sa.text(statement),
            {
                "contributor": CURATOR,
                "count": FILLER_TASKS,
                "dataset_id": filler,
                "version": TAXONOMY_REGISTRY.version,
            },
        )
    small = await _publication(session, name="small", seed="small", task_count=3)
    for ordinal in range(2):
        task = await _member(session, small, ordinal=ordinal, seed="small")
        await _classify(
            session,
            task,
            domain="finance_accounting",
            capability="research_information_retrieval",
        )
    hidden = await _member(
        session,
        small,
        ordinal=2,
        seed="small",
        contributor_id=READER,
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
    )
    await _classify(
        session, hidden, domain="health_medicine", capability="data_analysis_modeling"
    )
    await _without_apps(session, small)
    await session.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
    await session.execute(
        sa.text(
            "ANALYZE tasks, canonical_dataset_tasks, task_taxonomy_assignments,"
            " canonical_dataset_publications, benchmark_facet_pairs"
        )
    )
    return small


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk a plan's nodes, subplans included."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


#: The tables the stored read must not scan.
MEMBER_TABLES = {"tasks", "task_taxonomy_assignments", "canonical_dataset_tasks"}


async def _plans(
    session: AsyncSession, run: Callable[[], Awaitable[object]], marker: str
) -> list[dict[str, Any]]:
    """The planned shape of each statement *run* sends that holds *marker*."""
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _many) -> None:
        """Keep each statement with its parameters."""
        sent.append((statement, parameters))

    sa.event.listen(connection.sync_connection, "before_cursor_execute", capture)
    try:
        await run()
    finally:
        sa.event.remove(connection.sync_connection, "before_cursor_execute", capture)
    plans = []
    for statement, parameters in sent:
        if marker in statement:
            explained = await connection.exec_driver_sql(
                "EXPLAIN (FORMAT JSON) " + statement, parameters
            )
            plans.append(explained.scalar_one()[0]["Plan"])
    assert plans, marker
    return plans


def _member_scans(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's scans of tasks, assignments and memberships."""
    return [
        node for node in _plan_nodes(plan) if node.get("Relation Name") in MEMBER_TABLES
    ]
