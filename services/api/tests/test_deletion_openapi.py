"""Existing deletion APIs retain their public confirmation component identities."""

import ast
import re
from pathlib import Path

import pytest
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

import ge_api
from ge_api.routers import (
    analyses,
    custom_benchmarks,
    draft_deletion,
    owned_run_deletion,
)

DELETION_CASES = (
    (owned_run_deletion.router, "/runs/delete", "DeletionConfirmation"),
    (draft_deletion.router, "/drafts/{draft_id}/delete", "DraftDeletionConfirm"),
    (
        custom_benchmarks.router,
        "/custom-benchmarks/{benchmark_id}/delete",
        "BenchmarkDeletionConfirm",
    ),
    (analyses.router, "/analyses/{analysis_id}/delete", "DeletionConfirm"),
)
DELETION_COMPONENT_NAMES = frozenset(name for _, _, name in DELETION_CASES)
DELETION_ROUTES = tuple(
    route
    for router, path, _name in DELETION_CASES
    for route in router.routes
    if isinstance(route, APIRoute)
    and route.path == path
    and "POST" in (route.methods or ())
)


def _deletion_component_declarations(package: Path) -> dict[str, list[Path]]:
    """Find protected component declarations throughout the API source tree."""
    declaration_pattern = re.compile(
        r"\bclass\s+("
        + "|".join(re.escape(name) for name in DELETION_COMPONENT_NAMES)
        + r")\b"
    )
    declarations: dict[str, list[Path]] = {
        name: [] for name in DELETION_COMPONENT_NAMES
    }
    for source in package.rglob("*.py"):
        source_text = source.read_text(encoding="utf-8")
        if not declaration_pattern.search(source_text):
            continue
        tree = ast.parse(source_text)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name in declarations:
                declarations[node.name].append(source)
    return declarations


@pytest.mark.parametrize(
    "path,name", [(path, name) for _, path, name in DELETION_CASES]
)
def test_deletion_confirmation_schema_names(path, name):
    """Generated client imports keep their established names and token constraints."""
    document = get_openapi(title="test", version="1", routes=DELETION_ROUTES)
    schema = document["paths"][path]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert schema["$ref"] == f"#/components/schemas/{name}"
    component = document["components"]["schemas"][name]
    assert component["properties"]["preview_token"] == {
        "type": "string",
        "minLength": 1,
        "maxLength": 100,
        "title": "Preview Token",
    }


def _app_router_registrations(
    main_file: Path,
) -> dict[str, list[tuple[object, object]]]:
    """Read router registration arguments from the lightweight app factory source."""
    tree = ast.parse(main_file.read_text(encoding="utf-8"))
    app_factory = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "create_app"
    )
    registrations: dict[str, list[tuple[object, object]]] = {}
    for node in ast.walk(app_factory):
        if (
            not isinstance(node, ast.Call)
            or getattr(node.func, "attr", None) != "include_router"
        ):
            continue
        router = ast.unparse(node.args[0])
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        prefix = keywords.get("prefix")
        schema = keywords.get("include_in_schema")
        prefix_value = (
            ""
            if prefix is None
            else prefix.value
            if isinstance(prefix, ast.Constant)
            else None
        )
        schema_value = (
            True
            if schema is None
            else schema.value
            if isinstance(schema, ast.Constant)
            else None
        )
        registrations.setdefault(router, []).append((prefix_value, schema_value))
    return registrations


def test_deletion_routers_are_registered_in_the_app():
    """The app registers each deletion router once as schema-visible and unprefixed."""
    # This source check guards app inclusion and mount options independently.
    main_file = Path(__file__).parents[1] / "src/ge_api/main.py"
    registrations = _app_router_registrations(main_file)
    for router, _path, _name in DELETION_CASES:
        route = next(route for route in router.routes if isinstance(route, APIRoute))
        module_name = route.endpoint.__module__.rsplit(".", 1)[-1]
        assert registrations.get(f"{module_name}.router") == [("", True)]


def test_deletion_component_names_are_unique_across_api_sources():
    """Protected names are declared once in the API source tree."""
    package = Path(ge_api.__file__).parent
    declarations = _deletion_component_declarations(package)
    assert all(len(paths) == 1 for paths in declarations.values()), declarations


def test_deletion_component_scan_includes_other_schema_modules(tmp_path: Path):
    """Declarations outside router files still affect public component names."""
    (tmp_path / "routers").mkdir()
    (tmp_path / "schemas.py").write_text("", encoding="utf-8")
    schema = tmp_path / "task_qa_schemas.py"
    schema.write_text("class DeletionConfirm(BaseModel):\n    pass\n", encoding="utf-8")

    declarations = _deletion_component_declarations(tmp_path)

    assert declarations["DeletionConfirm"] == [schema]
