"""Skill2Env identities obey the shared service-account configuration contract."""

import pytest
from pydantic import ValidationError

from ge_core.config import Settings, Skill2EnvSettings

_FIELDS = ("generation_service_account", "validation_service_account")
_ACCOUNT = "creator@proj.iam.gserviceaccount.com"


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize(
    "email",
    ["", "creator@example.com", "creator", "creator@proj.iam.gserviceaccount.co"],
)
def test_invalid_phase_identity_refused_at_construction(field, email):
    """An invalid identity cannot produce settings for a conversion runner."""
    with pytest.raises(ValidationError, match=field):
        Skill2EnvSettings.model_validate({field: email})


@pytest.mark.parametrize("field", _FIELDS)
def test_environment_identity_refused_before_runner_construction(monkeypatch, field):
    """Nested operator settings fail loading before any runner can use them."""
    monkeypatch.setenv("GE_SKILL2ENV__" + field.upper(), "creator@example.com")
    with pytest.raises(ValidationError, match=field):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize("field", _FIELDS)
@pytest.mark.parametrize("email", [None, _ACCOUNT])
def test_valid_or_absent_phase_identity_is_preserved(field, email):
    """Exact service-account emails and optional identities retain their values."""
    settings = Skill2EnvSettings.model_validate({field: email})
    assert getattr(settings, field) == email


def test_absent_docker_identities_remain_optional():
    """Docker readiness does not require hosted phase identities."""
    settings = Skill2EnvSettings(
        enabled=True,
        backend="docker",
        codex_image="sha256:" + "a" * 64,
        isolation_policy_version="1",
    )
    assert (
        settings.generation_service_account
        is settings.validation_service_account
        is None
    )
    assert (
        settings.missing(
            egress_sidecar_image="registry.example/egress@sha256:" + "e" * 64
        )
        == []
    )


def test_hosted_phase_accounts_can_reuse_the_normal_runner_identity():
    """Standalone settings need an identity, while normal lane fallback is supported."""
    missing = Skill2EnvSettings().missing()
    assert set(_FIELDS).issubset(missing)
    settings = Skill2EnvSettings(
        generation_service_account=_ACCOUNT, validation_service_account=_ACCOUNT
    )
    assert "distinct_service_accounts" not in settings.missing()
    assert not set(_FIELDS).intersection(
        Skill2EnvSettings().missing(runner_service_account=_ACCOUNT)
    )
