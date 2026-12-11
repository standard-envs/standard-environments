"""Each direct port's source hash covers the ge_core and ge_cli_core modules its files
import."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import shutil
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from ge_core.harbor import import_environment
from ge_core.harbor.custom_agent_loader import load_custom_agent_class
from ge_core.harbor.custom_agents import CUSTOM_AGENT_BINDINGS, CustomAgentBinding
from ge_core.harbor.source_identity import (
    _resolved_source_path,
    custom_agent_source_paths,
    custom_agent_source_sha256,
    package_roots,
)
from ge_core.ports.gateway_route import GatewayProtocol, gateway_protocol_definition

#: These names are binding data the hash covers field by field; any other name
#: imported from the declaration file is flagged as unhashed.
_DECLARATION = "harbor/custom_agents.py"
_DECLARATION_NAMES = frozenset(
    {"CUSTOM_AGENT_BINDINGS", "CustomAgentBinding", "ModelAPIOperation"}
)
#: Packages a closure path may name a file in, searched in this order.
_PACKAGES = tuple(root.name for root in package_roots())


def _owner(path: str) -> str | None:
    """The first package holding the package-relative `path`, as the hash finds it."""
    return next((p for p in _PACKAGES if files(p).joinpath(path).is_file()), None)


def _module_file(module: str) -> str | None:
    """The package-relative file of a `ge_core` or `ge_cli_core` module (a root
    package is its `__init__.py`), or None for any other."""
    root, *parts = module.split(".")
    if root not in _PACKAGES:
        return None
    stem = "/".join(parts)
    for candidate in (
        (f"{stem}.py", f"{stem}/__init__.py") if stem else ("__init__.py",)
    ):
        if files(root).joinpath(candidate).is_file():
            return candidate
    return None


def _unhashed_imports(binding: CustomAgentBinding) -> set[tuple[str, str]]:
    """(importing file, imported file) for each first-party import outside the closure;
    a relative import resolves against the importing file's package."""
    closure = set(custom_agent_source_paths(binding))
    unhashed: set[tuple[str, str]] = set()
    for importer in sorted(path for path in closure if path.endswith(".py")):
        owner = _owner(importer)
        assert owner is not None, importer
        tree = ast.parse(files(owner).joinpath(importer).read_text())
        package = (owner, *PurePosixPath(importer).parent.parts)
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
                if path == _DECLARATION and name in _DECLARATION_NAMES:
                    continue
                if path is not None and path not in closure:
                    unhashed.add((importer, path))
    return unhashed


@pytest.mark.parametrize("binding", CUSTOM_AGENT_BINDINGS, ids=lambda b: b.name)
def test_the_source_closure_hashes_every_ge_core_module_a_port_runs(
    binding: CustomAgentBinding,
) -> None:
    """Every ge_core or ge_cli_core module a hashed file imports is hashed too."""
    assert _unhashed_imports(binding) == set()


@pytest.mark.parametrize(
    "code",
    [load_custom_agent_class, import_environment],
    ids=["loader", "import_environment"],
)
def test_editing_the_port_loader_moves_every_source_hash(
    code: Callable[..., object] | ModuleType, tmp_path: Path
) -> None:
    """Editing the loader that imports a port, or import_environment.py, changes
    every binding's hash."""
    # Review finding shown invalid: copying the whole package costs 0.09-0.12s per
    # case, and an exact copy keeps every closure path resolvable as it ships.
    root = Path(str(files("ge_core")))
    copy = tmp_path / "ge_core"
    shutil.copytree(root, copy, ignore=shutil.ignore_patterns("__pycache__"))
    source = inspect.getsourcefile(code)
    assert source is not None
    edited = copy / Path(source).relative_to(root)
    edited.write_text(edited.read_text() + "\n# edited\n")
    for binding in CUSTOM_AGENT_BINDINGS:
        assert custom_agent_source_sha256(
            binding, source_root=copy
        ) != custom_agent_source_sha256(binding, source_root=root)


def test_changing_any_binding_field_moves_its_source_hash() -> None:
    """A changed value in any binding field changes the hash, so the declaration
    file's data names need no file hash; a new field fails here until listed."""
    binding = CUSTOM_AGENT_BINDINGS[0]
    other = next(
        protocol
        for protocol in GatewayProtocol
        if protocol not in {binding.gateway_protocol, GatewayProtocol.UNPROVEN}
    )
    changed: dict[str, Any] = {
        "name": f"{binding.name}-changed",
        "import_path": f"{binding.import_path}Changed",
        "upstream_revision": "0" * 40,
        "direct_source_paths": binding.direct_source_paths[:-1],
        "model_api_operation": (
            "responses"
            if binding.model_api_operation == "chat_completions"
            else "chat_completions"
        ),
        "gateway_protocol": other,
        "gateway_channel": gateway_protocol_definition(other),
        "admission_blocker": "changed",
        "routing_symbol": "changed_symbol",
        "run_sampling_fields": (*binding.run_sampling_fields, "seed"),
    }
    assert set(changed) == {field.name for field in dataclasses.fields(binding)}
    original = custom_agent_source_sha256(binding)
    for field, value in changed.items():
        moved = custom_agent_source_sha256(
            dataclasses.replace(binding, **{field: value})
        )
        assert moved != original, field


def test_a_closure_path_resolves_under_the_first_package_holding_it(
    tmp_path: Path,
) -> None:
    """A path missing from ge_core is read from ge_cli_core; one that escapes its root
    still fails rather than falling through to the next."""
    core, cli_core = tmp_path / "ge_core", tmp_path / "ge_cli_core"
    for root in (core, cli_core):
        (root / "harbor").mkdir(parents=True)
    (cli_core / "harbor" / "pin.py").write_text("moved")
    (core / "both.py").write_text("core")
    (cli_core / "both.py").write_text("cli")
    (core / "escape.py").symlink_to(tmp_path / "outside.py")
    (tmp_path / "outside.py").write_text("outside")
    (cli_core / "escape.py").write_text("cli")
    roots = (core, cli_core)

    assert _resolved_source_path(roots, "harbor/pin.py").read_text() == "moved"
    assert _resolved_source_path(roots, "both.py").read_text() == "core"
    for missing_or_escaping in ("nowhere.py", "escape.py"):
        with pytest.raises(ValueError):
            _resolved_source_path(roots, missing_or_escaping)
