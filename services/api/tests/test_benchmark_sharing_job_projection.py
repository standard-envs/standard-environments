"""Shared job polls expose evidence while withholding submitter-only operations."""

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import (
    OWNER,
    STRANGER,
    _benchmark,
    _group,
    _trial,
)

from ge_api.db.tables import JobEnv, JobGatewayRoute
from ge_api.db.tables.custom_benchmarks import CustomBenchmarkShare
from ge_api.testing import as_user
from ge_core.models.load_settings import published_load_settings


@pytest.mark.parametrize("can_edit", [False, True])
@pytest.mark.parametrize("legacy_env", [False, True])
async def test_shared_job_poll_redacts_operator_fields(
    client, session, users, can_edit, legacy_env
):
    """View and Edit readers get public run settings, not raw operator fields."""
    benchmark, tasks = await _benchmark(session, 1)
    group = await _group(session, benchmark, tasks)
    job, trial = await _trial(session, group, tasks[0])
    job.external_ref = "private-runtime-process-123"
    job.last_error = "runner transport failed"
    job.estimated_usd = 0.5
    settings = {
        "cache_type_kv": "q8_0",
        "llama_extra_args": ["--api-key", "private-model-key"],
    }
    session.add(
        JobGatewayRoute(
            job_id=job.job_id,
            gateway_id="https://private-gateway.invalid",
            key_alias="private-key-alias",
            model="private-model-alias",
            secret_ref="secret://private-gateway-key",
            model_load_settings=settings,
            model_parallel_slots=2,
            model_sampling={"temperature": 0.2},
            judge_model_sampling={"temperature": 0.3},
            model_quantization="q8_0",
            judge_model_quantization="q4_0",
        )
    )
    session.add(JobEnv(job_id=job.job_id, name="REWARDKIT_JUDGE", value="claude-code"))
    if legacy_env:
        # Model an older deployment's rejected selector in this rolled-back test.
        await session.execute(
            sa.text("ALTER TABLE job_env DROP CONSTRAINT ck_job_env_exact_selector")
        )
        session.add(
            JobEnv(
                job_id=job.job_id,
                name="PRIVATE_LEGACY_SELECTOR",
                value="private-legacy-value",
            )
        )
    session.add(
        CustomBenchmarkShare(
            benchmark_id=benchmark.benchmark_id,
            user_id=STRANGER,
            can_edit=can_edit,
            granted_by=OWNER,
        )
    )
    await session.flush()
    job_id, trial_id = job.job_id, trial.trial_id
    session.expire_all()
    for user in (OWNER, "dev-admin", STRANGER):
        response = await client.get(f"/jobs/{job_id}", headers=as_user(user))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["trial_ids"] == [str(trial_id)]
        assert body["status"] == "succeeded"
        assert body["last_error"] == "runner transport failed"
        assert body["estimated_usd"] == 0.5
        assert body["model_sampling"] == {"temperature": 0.2}
        assert body["judge_model_sampling"] == {"temperature": 0.3}
        assert body["model_quantization"] == "q8_0"
        assert body["judge_model_quantization"] == "q4_0"
        assert body["model_parallel_slots"] == 2
        assert "private-legacy-value" not in response.text
        for hidden in (
            "private-key-alias",
            "private-model-alias",
            "private-gateway.invalid",
            "secret://private-gateway-key",
        ):
            assert hidden not in response.text
        if user != STRANGER:
            assert body["external_ref"] == "private-runtime-process-123"
            assert body["env"] == (
                {} if legacy_env else {"REWARDKIT_JUDGE": "claude-code"}
            )
            assert body["refused_env_names"] == (
                ["PRIVATE_LEGACY_SELECTOR"] if legacy_env else []
            )
            assert body["refused_env_count"] == int(legacy_env)
            assert body["model_load_settings"] == settings
        else:
            assert body["external_ref"] is None
            assert body["env"] == {}
            assert body["refused_env_names"] == []
            assert body["refused_env_count"] == 0
            assert body["model_load_settings"] == published_load_settings(settings)
            for hidden in (
                "private-runtime-process-123",
                "PRIVATE_LEGACY_SELECTOR",
                "private-model-key",
            ):
                assert hidden not in response.text
    assert (
        await client.get(f"/jobs/{job_id}", headers=as_user("dev-lab"))
    ).status_code == 404
