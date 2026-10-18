"""Antigravity plugin settings use only the credential kinds in its provider row."""

import pytest

from ge_api.db.tables import UserCredential
from ge_api.services.plugin_runs import PluginRunRefused, _check_route
from ge_core.models.credential import CredentialKind, CredentialProvider


def test_antigravity_plugin_route_refuses_api_keys():
    """A matching provider cannot admit a key its native plugin runner cannot use."""
    credential = UserCredential(
        provider=CredentialProvider.ANTIGRAVITY, kind=CredentialKind.API_KEY
    )
    with pytest.raises(PluginRunRefused) as error:
        _check_route("antigravity-cli", credential)
    assert error.value.code == "route_not_offered"
