"""A malformed optional AWS estate cannot disable unrelated providers."""

import json

import pytest
from pydantic import ValidationError

from ge_core.adapters.factory import build_services
from ge_core.aws_batch.models import AwsBatchSettings, RegionConfig
from ge_core.config import Settings


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("source", ["init", "env", "dotenv"])
@pytest.mark.parametrize(
    "invalid",
    [
        {"regions": [{"images": {"secret": "private-token"}}]},
        {"api_concurrency": "private-token"},
    ],
)
def test_invalid_aws_estate_is_unavailable_without_blocking_services(
    tmp_path, monkeypatch, enabled, source, invalid
):
    payload = {"enabled": enabled, **invalid}
    kwargs = {"_env_file": None, "data_dir": tmp_path}
    if source == "init":
        kwargs["awsbatch"] = payload
    elif source == "env":
        monkeypatch.setenv("GE_AWSBATCH", json.dumps(payload))
    else:
        dotenv = tmp_path / "settings.env"
        dotenv.write_text("GE_AWSBATCH='" + json.dumps(payload) + "'\n")
        kwargs["_env_file"] = dotenv
    settings = Settings(**kwargs)
    assert settings.is_local
    assert settings.awsbatch.enabled is False
    assert settings.awsbatch.regions == []
    reasons = settings.awsbatch.missing()
    assert len(reasons) == 1
    assert "AWS Batch configuration is invalid" in reasons[0]
    assert "private-token" not in repr(settings) + str(reasons)
    services = build_services(settings)
    assert services.runner_for("docker") is services.runner
    assert services.runner_for("awsbatch") is None


def test_valid_aws_settings_and_nested_override_are_preserved(monkeypatch):
    monkeypatch.setenv("GE_AWSBATCH", '{"api_concurrency": 17, "enabled": true}')
    monkeypatch.setenv("GE_AWSBATCH__ENABLED", "false")
    settings = Settings(_env_file=None)
    assert settings.awsbatch == AwsBatchSettings(api_concurrency=17, enabled=False)
    assert "configuration is invalid" not in str(settings.awsbatch.missing())


def test_direct_region_validation_still_refuses_legacy_images():
    with pytest.raises(ValidationError, match="legacy image map"):
        RegionConfig.model_validate({"images": {}})


def test_unrelated_invalid_configuration_still_fails():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, meter={"default_max_job_usd": "invalid"})


def test_valid_enabled_estate_still_registers_aws_runner(tmp_path):
    from ge_core.adapters.aws_batch_runner import AwsBatchRunner
    from ge_core.models.sandbox_images import CENTRAL_REPOSITORY

    image = CENTRAL_REPOSITORY + "/runner@sha256:" + "a" * 64
    payload = {
        "enabled": True,
        "account_id": "123456789012",
        "registry": {
            "audience": "wif-provider",
            "puller_service_account": "puller@example.iam.gserviceaccount.com",
        },
        "regions": [
            {
                "region": "us-east-2",
                "bucket": "bucket",
                "agent_queue": "aq",
                "grader_queue": "gq",
                "agent_template": "at",
                "grader_template": "gt",
                "agent_definition": "ad",
                "grader_definition": "gd",
                "agent_cluster": "ac",
                "grader_cluster": "gc",
                "subnets": {"az": "subnet"},
                "instance_types": ["m6i.xlarge"],
                "runner_image": image,
                "egress_sidecar_image": image,
                "registry_secret_arn": (
                    "arn:aws:secretsmanager:us-east-2:123456789012:secret:registry"
                ),
            }
        ],
    }
    settings = Settings(_env_file=None, data_dir=tmp_path, awsbatch=payload)
    assert settings.awsbatch == AwsBatchSettings.model_validate(payload)
    assert settings.awsbatch.missing() == []
    services = build_services(settings)
    assert isinstance(services.runner_for("awsbatch"), AwsBatchRunner)
