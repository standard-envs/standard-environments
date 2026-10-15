"""Public round comparisons retain safe configuration fields across viewers."""

from datetime import UTC, datetime
from uuid import uuid4

from run_groups_api_support import _benchmark
from test_trial_artifacts_api import RUNNER, STRANGER, _run, _task

from ge_api.db.tables import CompletedRound, JobGatewayRoute
from ge_api.testing import as_user
from ge_core.models.task import TaskVisibility


async def test_public_round_configuration_matches_owner_without_private_arguments(
    client, session, users, tmp_path
):
    """Nonowners read safe settings and fingerprints of private arguments."""
    dataset, _ = await _benchmark(session, count=1)
    task = await _task(
        session, name="public-configuration", visibility=TaskVisibility.BENCHMARK
    )
    trial = await _run(session, tmp_path, task=task)
    private_args = ["--api-key", "private-launch-key", "--model", "/private/model"]
    session.add(
        JobGatewayRoute(
            job_id=trial.job_id,
            gateway_id="https://private-gateway.test",
            key_alias=f"private-key-alias-{trial.job_id}",
            model="model",
            secret_ref="secret:private-route",
            model_quantization="q4",
            judge_model_quantization="q8",
            model_sampling_temperature=0.2,
            judge_model_sampling_temperature=0.7,
            model_parallel_slots=4,
            model_load_cache_type_kv="q8_0",
            model_load_llama_extra_args=private_args,
        )
    )
    round_id = uuid4()
    session.add(
        CompletedRound(
            round_id=round_id,
            dataset_id=dataset,
            config_digest="public-configuration",
            round_pool="community",
            round_number=1,
            member_trial_ids=[trial.trial_id],
            membership_digest="sha256:" + "a" * 64,
            completed_at=datetime.now(UTC),
        )
    )
    await session.flush()
    url = f"/observability/round/{round_id}"
    owner_response = await client.get(url, headers=as_user(RUNNER))
    public_response = await client.get(url, headers=as_user(STRANGER))
    assert owner_response.status_code == 200, owner_response.text
    assert public_response.status_code == 200, public_response.text
    owner = owner_response.json()["jobs"][str(trial.job_id)]
    public = public_response.json()["jobs"][str(trial.job_id)]
    expected = {
        "model_quantization": "q4",
        "judge_model_quantization": "q8",
        "model_sampling": {"temperature": 0.2},
        "judge_model_sampling": {"temperature": 0.7},
        "model_parallel_slots": 4,
    }
    assert {key: public[key] for key in expected} == expected
    assert {key: owner[key] for key in expected} == expected
    assert owner["model_load_settings"]["llama_extra_args"] == private_args
    assert public["model_load_settings"]["cache_type_kv"] == "q8_0"
    fingerprint = public["model_load_settings"]["llama_extra_args"]
    assert isinstance(fingerprint, str) and fingerprint.startswith("sha256:")
    assert (
        not {"secret_ref", "gateway_id", "key_alias", "env", "credentials"}
        & public.keys()
    )
    for private_value in [
        "private-launch-key",
        "/private/model",
        "private-gateway.test",
        "secret:private-route",
    ]:
        assert private_value not in public_response.text
