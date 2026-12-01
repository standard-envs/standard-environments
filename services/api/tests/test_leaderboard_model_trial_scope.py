"""Retries and regrades outside launch membership reach the prepared model page."""

import pytest
from custom_benchmark_rounds_api_support import ADMIN
from test_leaderboard_model_consistency import _save

from ge_api.db.tables import Trial
from ge_api.leaderboard_model_schemas import LeaderboardModelSettingsWrite
from ge_api.services import analyze_rebuild
from ge_api.services import leaderboard_model_groups as groups
from ge_api.services.evaluation_config import public_evaluation_configuration_digest
from ge_core.ports.identity import Principal, Role


def _catalog_trial_insert(session, _context, _instances):
    """Insert eligible evidence for an identity absent from every configured group."""
    for row in session.new:
        if isinstance(row, Trial):
            assert row.evaluation_config is not None
            row.evaluation_config = {
                **row.evaluation_config,
                "model_name": "catalog-only-model",
            }
            row.model_name = "catalog-only-model"
            row.evaluation_config_digest = public_evaluation_configuration_digest(
                row.evaluation_config
            )


async def _save_audience(session, dataset, tasks, user):
    """Prepare a real matching model row for each public or personal audience."""
    kind = "public" if user == ADMIN else "custom"
    principal = Principal(
        user_id=user, role=Role.ADMIN if user == ADMIN else Role.CONTRIBUTOR
    )
    context = await _save(
        session, groups.ModelGroupOwner(dataset, principal, kind=kind), tasks
    )
    current = await groups.read_model_settings(session, context)
    return await groups.write_model_settings(
        session,
        context,
        LeaderboardModelSettingsWrite(
            version=current.version,
            task_ids=current.task_ids,
            groups=[current.groups[0].model_copy(update={"model_name": "gpt-test"})],
        ),
    )


@pytest.mark.parametrize("regrade", [False, True])
async def test_retry_and_regrade_invalidate_prepared_model_evidence(
    session, users, regrade
):
    """A replacement outside launch membership refreshes its retained root sample."""
    from datetime import timedelta

    from custom_benchmark_rounds_api_support import FINISHED, _benchmark, _trial
    from leaderboard_groups_support import page_with_evidence
    from test_custom_benchmark_leaderboard import _launch
    from test_leaderboard_model_refresh import _settings

    from ge_api.testing import drain_score_queue, stored_setup, worker_sessions

    benchmark, tasks = await _benchmark(session, 1)
    run = await _launch(session, benchmark, tasks, tasks)
    source, original = await _trial(
        session, run, tasks[0], reward=0.2 if regrade else None, failed=not regrade
    )
    settings, _ = await _settings(session, benchmark, tasks)
    await drain_score_queue(session)
    await session.refresh(settings)
    assert not settings.dirty
    replacement, final = await _trial(
        session,
        run,
        tasks[0],
        reward=0.6,
        member=False,
        retry_of=None if regrade else source,
        finished_at=FINISHED + timedelta(days=1),
    )
    if regrade:
        replacement.retry_of_trial_id = original.trial_id
        replacement.source_agent_job_id = source.job_id
    await session.flush()
    await drain_score_queue(session, rebuild=False)
    await session.refresh(settings)
    assert settings.dirty
    await analyze_rebuild.rebuild_all_marked(worker_sessions(session))
    await session.refresh(settings)
    assert not settings.dirty
    page = await page_with_evidence(session, await stored_setup(session, settings))
    item = page["items"][0]
    assert item["mean_score"] == pytest.approx(0.6)
    assert item["completed_rounds"] == 1
    assert [e["trial_id"] for e in item["evidence"]] == [str(final.trial_id)]
