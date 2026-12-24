"""Contracts the `se` CLI shares with the platform."""

import os


def harbor_telemetry_env() -> dict[str, str]:
    """Harbor's usage reports off, unless someone set the variable on purpose."""
    return {"HARBOR_TELEMETRY": os.environ.get("HARBOR_TELEMETRY") or "0"}


# Applied in the package our processes load, so a child that inherits their env has it.
os.environ.update(harbor_telemetry_env())
