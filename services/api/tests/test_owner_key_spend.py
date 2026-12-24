"""Keep spend on the owner's keys owner-only, with local fixture compatibility."""

import inspect
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import JobGatewayRoute
from ge_api.services import jobs, run_group_retries
from ge_api.services.owner_key_spend import may_spend_owner_keys, spends_owner_keys
from ge_core.config import IdentityBackend, IdentitySettings, Settings
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize(
    "operation",
    [
        jobs._retry_gateway_route,
        jobs._regrade_judge_route,
        jobs._regrade_source_judge_route,
        jobs.retry_agent_job,
        jobs.retry_grading_job,
        jobs.submit_task_job,
        run_group_retries.retry_run_group_failures,
        run_group_retries._retry_run_group_failures,
    ],
)
def test_owner_key_authorization_is_a_required_keyword(operation) -> None:
    """Every caller must choose whether it may spend the owner's keys."""
    parameter = inspect.signature(operation).parameters["may_spend_owner_keys"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    ("environment", "backend"),
    [
        ("local", IdentityBackend.DEV_HEADER),
        ("local", IdentityBackend.OIDC),
        ("dev-hosted", IdentityBackend.OIDC),
    ],
)
def test_owner_key_spend_requires_the_owner_for_real_identities(
    role, environment, backend
):
    """A local OIDC login is a real identity even while Temporal stays local."""
    identity = IdentitySettings(
        backend=backend,
        workos_client_id="client_synthetic_spend",
        oidc_issuer="https://api.workos.com/user_management/client_synthetic_spend",
    )
    settings = Settings(_env_file=None, environment_name=environment, identity=identity)  # type: ignore[call-arg]
    principal = Principal(user_id="synthetic-user", role=role)
    expected = role is Role.ADMIN or backend is IdentityBackend.DEV_HEADER
    assert may_spend_owner_keys(principal, settings) is expected


def test_a_route_is_a_callers_own_key_exactly_when_it_names_a_credential() -> None:
    """The `funding_route` column only restates the credential id, so a column that
    disagrees with it (never storable: the CHECK refuses) cannot change the answer."""
    own_key = JobGatewayRoute(credential_id=uuid4(), funding_route="platform")
    owner_keys = JobGatewayRoute(credential_id=None, funding_route="byo_api_key")

    assert own_key.is_byok is True
    assert owner_keys.is_byok is False
    compiled = str(sa.select(JobGatewayRoute.is_byok).compile())
    assert "job_gateway_routes.credential_id IS NOT NULL" in compiled
    assert "funding_route" not in compiled


@pytest.mark.parametrize(
    ("is_byok", "entry", "judge", "spends"),
    [
        (False, "gpt-5.5", None, True),
        (True, "gpt-5.5", None, False),
        (False, "sh-a08ef901-unsloth-qwen3.8", None, False),
        (False, "sh-a08ef901-unsloth-qwen3.8", "gpt-5.5", True),
        # A team's seat is stored under its model's own name, and a typed name that only
        # looks like one is an OpenRouter model.
        (False, "self-hosted/unsloth/qwen3.8", None, False),
        (False, "openrouter/self-hosted/unsloth/qwen3.8", None, True),
        (False, "sh-a08ef901-unsloth-qwen3.8", "cheaperinference/self-hosted/x", True),
    ],
)
def test_a_route_spends_the_owner_keys_unless_own_key_or_all_self_hosted(
    is_byok: bool, entry: str, judge: str | None, spends: bool
) -> None:
    """A caller's own key and a fully self-hosted route spend none of the owner's."""
    assert spends_owner_keys(is_byok, entry, judge) is spends
