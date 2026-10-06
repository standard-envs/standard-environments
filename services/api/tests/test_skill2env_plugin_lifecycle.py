"""Creation kinds require registered platform lifecycle handlers."""

import pytest


def test_creation_plugin_requires_platform_lifecycle(monkeypatch):
    """Registered creation kinds cannot fall through to ordinary Harbor ingestion."""
    import ge_api.plugins.registry as registry
    from ge_core.plugins.registry import task_creation_plugins

    for plugin in task_creation_plugins():
        assert registry.lifecycle_for(plugin.job_kind).plugin is plugin
    assert registry.lifecycle_for("harbor_run") is None
    monkeypatch.setattr(registry, "job_plugin_lifecycles", lambda: ())
    with pytest.raises(ValueError, match="no platform lifecycle"):
        registry.lifecycle_for("skill2env_generate")


@pytest.mark.parametrize("fault", ["job", "phase"])
async def test_checkpoint_refuses_crossed_conversion_progress(session, users, fault):
    """Foreign progress or an unknown phase never changes the durable generation."""
    import json
    from uuid import uuid4

    from test_skill2env_portfolio import generated_task

    from ge_api.db.tables import JobSubmission
    from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvTaskOrigin
    from ge_api.plugins.skill2env import checkpoint
    from ge_core.ports.runner import RunHandle, RunStatus

    task = await generated_task(session, users)
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    generation = await session.get(Skill2EnvGeneration, origin.generation_id)
    job = await session.get(JobSubmission, generation.job_id)
    snapshot = {
        "job_id": str(uuid4() if fault == "job" else job.job_id),
        "phase": "unknown" if fault == "phase" else "generation",
    }
    current = RunHandle(
        job_id=job.job_id, status=RunStatus.RUNNING, external_ref=json.dumps(snapshot)
    )
    before = generation.stage
    with pytest.raises(ValueError, match="identity or phase mismatch"):
        await checkpoint(session, job, current)
    assert generation.stage == before
