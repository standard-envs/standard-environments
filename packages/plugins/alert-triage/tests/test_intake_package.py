"""The intake package exposes every function the manifest names: the worker and the API
load them by name, so a missing one would fail only at runtime."""

import tomllib

from at_support import PLUGIN
from step_world import step_module

intake = step_module("intake")


def test_the_intake_package_has_every_function_the_manifest_names() -> None:
    """Each `src/intake:<name>` in `plugin.toml` is one of the package's exports."""
    manifest = tomllib.loads((PLUGIN / "plugin.toml").read_text())
    named = [
        entry.split(":", 1)[1]
        for table in (manifest["trigger"], manifest["slack"], manifest["sign_in"])
        for entry in table.values()
        if isinstance(entry, str) and entry.startswith("src/intake:")
    ]
    assert sorted(named) == sorted(intake.__all__)
    assert all(callable(getattr(intake, name)) for name in named)
