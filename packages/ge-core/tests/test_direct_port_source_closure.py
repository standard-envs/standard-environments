"""Each direct port's source hash covers the ge_core modules its files import."""

from __future__ import annotations

import ast
from importlib.resources import files

import pytest

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS, CustomAgentBinding
from ge_core.harbor.source_identity import custom_agent_source_paths

#: Key names a port shares with the runner or recorder, which import the same name.
_SHARED_KEYS = {
    ("harbor/trajectory_metrics.py", "SERVED_BY_CALLS_KEY"),
    ("models/provider_upstreams.py", "PROMPT_CACHE_MODELS_ENV"),
}
#: Hashed through the binding's declared fields rather than as a file.
_DECLARATION = "harbor/custom_agents.py"


def _module_file(module: str) -> str | None:
    """The package-relative file of a `ge_core` module, or None for any other."""
    if not module.startswith("ge_core."):
        return None
    relative = module.removeprefix("ge_core.").replace(".", "/")
    for candidate in (f"{relative}.py", f"{relative}/__init__.py"):
        if files("ge_core").joinpath(candidate).is_file():
            return candidate
    return None


def _unhashed_imports(binding: CustomAgentBinding) -> set[tuple[str, str]]:
    """(importing file, imported file) for each ge_core import outside the closure."""
    closure = set(custom_agent_source_paths(binding))
    unhashed: set[tuple[str, str]] = set()
    for importer in closure:
        tree = ast.parse(files("ge_core").joinpath(importer).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [(node.module, alias.name) for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [(alias.name, "") for alias in node.names]
            else:
                continue
            for module, name in names:
                path = (name and _module_file(f"{module}.{name}")) or _module_file(
                    module
                )
                if path is None or path == _DECLARATION or path in closure:
                    continue
                if (path, name) not in _SHARED_KEYS:
                    unhashed.add((importer, path))
    return unhashed


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda b: b.name)
def test_the_source_closure_hashes_every_ge_core_module_a_port_runs(
    binding: CustomAgentBinding,
) -> None:
    """A module a hashed file imports is hashed too, except a shared key name."""
    assert _unhashed_imports(binding) == set()
