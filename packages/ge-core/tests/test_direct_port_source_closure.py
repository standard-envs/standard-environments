"""Each direct port's source hash covers the ge_core modules its files import."""

from __future__ import annotations

import ast
from importlib.resources import files
from pathlib import PurePosixPath

import pytest

from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS, CustomAgentBinding
from ge_core.harbor.source_identity import custom_agent_source_paths

#: Hashed through the binding's declared fields rather than as a file.
_DECLARATION = "harbor/custom_agents.py"


def _module_file(module: str) -> str | None:
    """The package-relative file of a `ge_core` module (the root package is its
    `__init__.py`), or None for any other."""
    root, *parts = module.split(".")
    if root != "ge_core":
        return None
    stem = "/".join(parts)
    for candidate in (
        (f"{stem}.py", f"{stem}/__init__.py") if stem else ("__init__.py",)
    ):
        if files("ge_core").joinpath(candidate).is_file():
            return candidate
    return None


def _unhashed_imports(binding: CustomAgentBinding) -> set[tuple[str, str]]:
    """(importing file, imported file) for each ge_core import outside the closure;
    a relative import resolves against the importing file's package."""
    closure = set(custom_agent_source_paths(binding))
    unhashed: set[tuple[str, str]] = set()
    for importer in sorted(path for path in closure if path.endswith(".py")):
        tree = ast.parse(files("ge_core").joinpath(importer).read_text())
        package = ("ge_core", *PurePosixPath(importer).parent.parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                base = package[: len(package) - node.level + 1] if node.level else ()
                module = ".".join((*base, *([node.module] if node.module else [])))
                names = [(module, alias.name) for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [(alias.name, "") for alias in node.names]
            else:
                continue
            for module, name in names:
                # Review finding shown invalid: parent package __init__ files
                # stay unhashed. What they load on import only defines names,
                # and a port using one imports it from the package, which
                # resolves to that __init__.py and fails here.
                path = (name and _module_file(f"{module}.{name}")) or _module_file(
                    module
                )
                if path is not None and path != _DECLARATION and path not in closure:
                    unhashed.add((importer, path))
    return unhashed


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda b: b.name)
def test_the_source_closure_hashes_every_ge_core_module_a_port_runs(
    binding: CustomAgentBinding,
) -> None:
    """Every ge_core module a hashed file imports is hashed too."""
    assert _unhashed_imports(binding) == set()
