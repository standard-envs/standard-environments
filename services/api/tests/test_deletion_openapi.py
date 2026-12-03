"""Existing deletion APIs retain their public confirmation component identities."""

import ast
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute, APIRouter

import ge_api
from ge_api.main import create_app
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


def test_deletion_routers_are_registered_in_the_app(monkeypatch: pytest.MonkeyPatch):
    """The app registers each deletion router once as schema-visible and unprefixed."""
    registrations: list[tuple[APIRouter, str, bool]] = []
    include_router = FastAPI.include_router

    def capture_registration(app: FastAPI, router: APIRouter, **kwargs: Any) -> None:
        """Record the registration before calling FastAPI's original method."""
        registrations.append(
            (
                router,
                kwargs.get("prefix", ""),
                kwargs.get("include_in_schema", True),
            )
        )
        include_router(app, router, **kwargs)

    monkeypatch.setattr(FastAPI, "include_router", capture_registration)
    create_app()

    expected = tuple(router for router, _path, _name in DELETION_CASES)
    for router in expected:
        assert registrations.count((router, "", True)) == 1
    assert all(
        prefix == "" and include_in_schema
        for router, prefix, include_in_schema in registrations
        if any(router is expected_router for expected_router in expected)
    )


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
