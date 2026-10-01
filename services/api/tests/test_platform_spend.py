"""Keep real-identity platform spend owner-only, with local fixture compatibility."""

import pytest

from ge_api.services.platform_spend import may_spend_platform
from ge_core.config import IdentityBackend, IdentitySettings, Settings
from ge_core.ports.identity import Principal, Role


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize(
    ("environment", "backend"),
    [
        ("local", IdentityBackend.DEV_HEADER),
        ("local", IdentityBackend.OIDC),
        ("dev-hosted", IdentityBackend.OIDC),
    ],
)
def test_platform_spend_requires_the_owner_for_real_identities(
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
    assert may_spend_platform(principal, settings) is expected
