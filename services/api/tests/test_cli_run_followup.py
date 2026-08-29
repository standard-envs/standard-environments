"""Selection of publications awaiting retained CLI-run projection."""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects import postgresql

from ge_api.services.dataset_pipelines import list_cli_run_followup_candidates


class _Scalars:
    def all(self) -> list[str]:
        return ["example/a", "example/b"]


class _RecordingSession:
    statement: Any = None

    async def scalars(self, statement: Any) -> _Scalars:
        self.statement = statement
        return _Scalars()


async def test_followup_query_selects_only_unimported_completed_publications() -> None:
    session = _RecordingSession()

    selected = await list_cli_run_followup_candidates(session)  # type: ignore[arg-type]

    assert selected == ("example/a", "example/b")
    compiled = session.statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    sql = " ".join(str(compiled).split())
    assert "dataset_pipeline_definitions.active IS true" in sql
    assert "dataset_pipeline_runs.status = 'succeeded'" in sql
    assert "dataset_pipeline_runs.stage = 'complete'" in sql
    assert "dataset_pipeline_runs.replay_verified IS true" in sql
    assert "dataset_pipeline_runs.publication_dataset_id IS NOT NULL" in sql
    assert "NOT (EXISTS (SELECT cli_job_imports.job_id" in sql
    assert (
        "cli_job_imports.dataset_id = dataset_pipeline_runs.publication_dataset_id"
        in sql
    )
