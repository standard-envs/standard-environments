"""The intake package imports on its own, as the worker and the API load it (a top-level
package, so nothing may reach above it), and exposes every function the manifest names."""

import importlib
import tomllib

import pytest
from at_support import PLUGIN


def test_the_intake_package_has_every_function_the_manifest_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each `src/intake:<name>` in `plugin.toml` is one of the package's exports."""
    monkeypatch.syspath_prepend(str(PLUGIN / "src"))
    monkeypatch.delitem(__import__("sys").modules, "intake", raising=False)
    intake = importlib.import_module("intake")
    manifest = tomllib.loads((PLUGIN / "plugin.toml").read_text())
    named = [
        entry.split(":", 1)[1]
        for table in (manifest["trigger"], manifest["slack"], *manifest["sign_ins"], manifest["sources"])
        for entry in table.values()
        if isinstance(entry, str) and entry.startswith("src/intake:")
    ]
    assert sorted(named) == sorted(intake.__all__)
    assert all(callable(getattr(intake, name)) for name in named)
