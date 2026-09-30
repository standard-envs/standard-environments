"""The API's own hidden controls say where they are on (ge_core.deployment_switches)."""

from __future__ import annotations

from ge_api.settings import ApiSettings
from ge_core.deployment_switches import DEPLOYMENT_SWITCHES


def test_every_hidden_api_control_declares_where_it_is_on() -> None:
    """Every ApiSettings bool defaulting off has a deployment switch row."""
    hidden = [
        f"GE_API_{name.upper()}"
        for name, field in ApiSettings.model_fields.items()
        if field.annotation is bool and field.default is False
    ]
    declared = {row.env for row in DEPLOYMENT_SWITCHES}

    assert hidden, "ApiSettings no longer has a hidden control to check"
    assert [name for name in hidden if name not in declared] == []
