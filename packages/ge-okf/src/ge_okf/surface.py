"""The code layer of the OKF graph: which tests are aimed at which source files, as
`scripts/surface_map.py` finds them, and one change drawn from the same map."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from ge_okf.models import (
    ConfidenceLevel,
    GraphEdge,
    GraphNode,
    NodeType,
    RelationType,
)

if TYPE_CHECKING:
    from ge_okf.graph import KnowledgeGraphBuilder

_MODULE_NAME = "ge_okf_surface_map"


def load_surface_map(root: Path) -> ModuleType | None:
    """This tool's own map module, or `None` when *root* has no map script: the graph
    hook runs on any checked-out branch, so the branch's copy is never imported."""
    path = Path(__file__).resolve().parents[4] / "scripts" / "surface_map.py"
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, path)
    if not (root / "scripts" / "surface_map.py").is_file() or not path.is_file():
        return None
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    spec.loader.exec_module(module)
    return module


def _node(identifier: str, label: str, kind: str, domain: str) -> GraphNode:
    """A graph node for one file or group of files in the code layer."""
    return GraphNode(
        id=identifier,
        label=label,
        concept_type=kind,
        file_type=NodeType.SOURCE_CODE,
        domain=domain,
        source_file=identifier,
        status="unverified",
        tags=[domain],
    )


def _aimed_at(source: str, target: str, kind: str) -> GraphEdge:
    """An edge from a test, or a group of tests, to the code it is aimed at."""
    return GraphEdge(
        source=source,
        target=target,
        relation=RelationType.AIMED_AT,
        confidence=ConfidenceLevel.EXTRACTED,
        provenance=f"surface_map:{kind}",
        weight=1.0,
    )


def add_code_layer(builder: KnowledgeGraphBuilder, root: Path) -> None:
    """Add every source and test file, and each test's edges to what it is aimed at."""
    module = load_surface_map(root)
    if module is None:
        return
    try:
        files, _parsed = module.read_facts(root, module.cache_path(root))
    except subprocess.CalledProcessError:
        return
    current = module.build(files)
    for source in sorted(current.sources):
        builder._add_node(_node(source, Path(source).name, "SourceCode", "codebase"))
    for test, sources in current.aimed().items():
        builder._add_node(_node(test, Path(test).name, "TestCode", "tests"))
        for source in sorted(sources):
            builder._add_edge(_aimed_at(test, source, "aimed"))


def branch_point(root: Path, base: str) -> str:
    """The commit where the checkout left *base*, so later commits on it don't count."""
    found = subprocess.run(
        ["git", "-C", str(root), "merge-base", base, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return found.stdout.strip()


def changed_paths(root: Path, base: str) -> list[str]:
    """The files that differ between *base* and the checked-out commit."""
    listed = subprocess.run(
        ["git", "-C", str(root), "diff", "--name-only", base, "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return listed.stdout.split()


def draw_surface(
    builder: KnowledgeGraphBuilder, module: ModuleType, picked: Any
) -> None:
    """Add what a change touched, the tests it chose and, per area, those left out."""
    every: set[str] = set()
    for change in picked.changes:
        tests = picked.chosen.get(change.path, {})
        every |= set(tests)
        builder._add_node(
            _node(change.path, Path(change.path).name, "Changed", "changed")
        )
        for test, kind in sorted(tests.items()):
            builder._add_node(
                _node(test, Path(test).name, "ChosenTest", module.test_root(test))
            )
            builder._add_edge(_aimed_at(test, change.path, kind))
    for change in picked.changes:
        left = Counter(
            module.test_root(test)
            for test in module.linked(picked.current, change.path)
            if test not in every
        )
        for area, count in sorted(left.items()):
            identifier = f"left-out:{area}"
            builder._add_node(
                _node(identifier, f"{area}: left out", "LeftOut", "left out")
            )
            builder._add_edge(_aimed_at(identifier, change.path, f"left out {count}"))
