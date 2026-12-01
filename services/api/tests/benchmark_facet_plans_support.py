"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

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


def _plan_nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk a plan's nodes, subplans included."""
    yield plan
    for child in plan.get("Plans", []):
        yield from _plan_nodes(child)


#: The tables the stored read must not scan.
MEMBER_TABLES = {"tasks", "task_taxonomy_assignments", "canonical_dataset_tasks"}
