"""A run group launch's database work grows by its job rows only, never by reads."""

import pytest
import sqlalchemy as sa
from run_groups_api_support import (
    USER,
    _benchmark,
    _listed_codex,
    _oauth_credential,
    _stub_lane_reasons,
)

from ge_api.db.tables import RunGroupSummaryAsk, ScoreRefreshQueue
from ge_api.services.score_drain import set_score_drain_starter
from ge_api.testing import as_user, statement_log


@pytest.fixture
def drain_starter():
    """Production's API names a drain starter, so a launch leaves bulk scores queued."""

    async def started() -> None:
        """Start nothing; the worker's drain is out of scope here."""

    set_score_drain_starter(started)
    yield
    set_score_drain_starter(None)


async def test_each_added_task_adds_only_its_job_and_credential_rows(
    client, session, users, monkeypatch, fake_catalogs, drain_starter
):
    """2026-11-01: a 254-task codex launch ran 2,846 statements, about 11 per task,
    because every task re-read the same sign-in, model list, release and clock."""
    del fake_catalogs
    dataset_id, tasks = await _benchmark(session, count=8)
    sign_in = _oauth_credential(label="OAI Main", default=True)
    session.add(sign_in)
    await session.flush()
    await _listed_codex(session, str(sign_in.credential_id), slugs=["gpt-6-astra"])

    async def resolved_sandboxes(_selection, *, tasks, **_kwargs):
        """Every task resolves to one gcpbatch plan, as production's do."""
        plan = {"project_id": "p", "region": "us-east1", "machine_type": "n2"}
        return [("gcpbatch", plan) for _task in tasks]

    _stub_lane_reasons(monkeypatch, "gcpbatch", [])
    monkeypatch.setattr(
        "ge_api.routers.run_groups.resolve_run_group_sandboxes", resolved_sandboxes
    )

    async def launch(count: int) -> int:
        """Launch the first *count* tasks and return the statements it ran."""
        # Earlier writes share this test's transaction; a production launch commits
        # its own, so it never projects scores or recalculates groups queued before it.
        await session.execute(sa.delete(ScoreRefreshQueue))
        await session.execute(sa.delete(RunGroupSummaryAsk))
        body = {
            "dataset_id": str(dataset_id),
            "selection": {
                "mode": "subset",
                "task_ids": [str(task.task_id) for task in tasks[:count]],
            },
            "idempotency_key": f"statements-{count}",
            "run": {
                "agents": ["codex"],
                "models": ["openai/gpt-6-astra"],
                "credential_id": str(sign_in.credential_id),
                "n_attempts": 1,
                "sandbox": {"provider": "gcpbatch"},
            },
        }
        with statement_log(session) as statements:
            response = await client.post(
                "/run-groups", json=body, headers=as_user(USER)
            )
        assert response.status_code == 202, response.text
        return len([s for s in statements if "SAVEPOINT" not in s])

    two, eight = await launch(2), await launch(8)

    assert eight - two <= 2 * 6
