"""Selection of publications awaiting retained CLI-run projection."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from uuid import UUID

from sqlalchemy.dialects import postgresql

from ge_api.services.cli_run_artifacts import DatasetPublicationTarget
from ge_api.services.cli_run_import import resolve_canonical_target
from ge_api.services.dataset_pipelines import list_cli_run_followup_candidates

PUBLICATION_A = UUID("11111111-1111-4111-8111-111111111111")
PUBLICATION_B = UUID("22222222-2222-4222-8222-222222222222")


class _RecordingSession:
    statement: Any = None

    async def execute(self, statement: Any) -> list[tuple[str, UUID]]:
        self.statement = statement
        return [("example/a", PUBLICATION_A), ("example/a", PUBLICATION_B)]


async def test_followup_query_selects_only_unimported_completed_publications() -> None:
    session = _RecordingSession()

    selected = await list_cli_run_followup_candidates(session)  # type: ignore[arg-type]

    assert selected == (
        DatasetPublicationTarget("example/a", PUBLICATION_A),
        DatasetPublicationTarget("example/a", PUBLICATION_B),
    )
    compiled = session.statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(compiled).split())
    assert "dataset_pipeline_definitions.active IS true" in sql
    assert "dataset_pipeline_runs.status = 'succeeded'" in sql
    assert "dataset_pipeline_runs.stage = 'complete'" in sql
    assert "dataset_pipeline_runs.replay_verified IS true" in sql
    assert "dataset_pipeline_runs.publication_dataset_id IS NOT NULL" in sql
    assert (
        "SELECT DISTINCT dataset_pipeline_definitions.catalog_dataset_id, "
        "dataset_pipeline_runs.publication_dataset_id" in sql
    )
    assert "NOT (EXISTS (SELECT cli_job_imports.job_id" in sql
    assert (
        "cli_job_imports.dataset_id = dataset_pipeline_runs.publication_dataset_id"
        in sql
    )


async def test_canonical_target_resolution_pins_the_selected_publication() -> None:
    publication_id = PUBLICATION_A
    publication = SimpleNamespace(dataset_id=publication_id)
    membership = SimpleNamespace(source_task_id="task-a")
    task = SimpleNamespace()

    class _Result:
        def all(self):
            return [(membership, task)]

    class _Session:
        statement: Any = None

        async def scalar(self, statement):
            self.statement = statement
            return publication

        async def execute(self, statement):
            return _Result()

    session = _Session()
    artifact = SimpleNamespace(
        catalog_dataset_id="example/a",
        task_name="example/task-a",
        source_task_id_hint="task-a",
    )

    target = await resolve_canonical_target(  # type: ignore[arg-type]
        session,  # type: ignore[arg-type]
        artifact,
        publication_dataset_id=publication_id,
    )

    compiled = session.statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(compiled).split())
    assert target.publication is publication
    assert f"canonical_dataset_publications.dataset_id = '{publication_id}'" in sql
    assert "ORDER BY" not in sql
