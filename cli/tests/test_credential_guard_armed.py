"""The credentials guard covers every suite, not only the API and worker (STA-141)."""

from ge_api.testing import CREDENTIAL_GUARD


def test_the_credentials_guard_is_armed_in_the_cli_suite() -> None:
    """The root conftest arms the guard for every test, so a CLI test cannot read a real
    credentials file or start the real `security` either."""
    assert CREDENTIAL_GUARD.armed
