"""Ticket 113 RED tracers for bundle-native app selection.

New drafts are selector-ready: they name the certified minimal image and carry
no task-local Dockerfile. Apps declaring required credentials remain visible but
selection fails closed until a separate app-credential domain exists.
"""

from __future__ import annotations

import base64
import importlib
import importlib.util
import tomllib
from pathlib import Path

import pytest
from openapi_contract_support import scoped_openapi

from ge_api.main import create_app
from ge_api.services.image_spec import directory_digest
from ge_api.testing import as_user

SHA_A = "sha256:" + "a" * 64
REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_ROOT = REPO_ROOT / "catalog" / "mcp"


async def _read(client, users, draft_id: str, path: str) -> tuple[str, str]:
    response = await client.get(
        f"/drafts/{draft_id}/files/{path}",
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 200, response.text
    return response.json()["content"], response.json()["revision_id"]


def test_app_selection_route_is_explicit_in_openapi() -> None:
    document = scoped_openapi(create_app(), "/drafts/{draft_id}/apps")

    assert "/drafts/{draft_id}/apps" in document["paths"], (
        "ticket 113 has no app-selection mutation route"
    )
    operation = document["paths"]["/drafts/{draft_id}/apps"]["put"]
    assert operation["responses"]["202"]["content"]["application/json"]["schema"]
    assert set(operation["responses"]) >= {"202", "401", "404", "409", "422", "503"}


def test_selection_marker_cannot_substitute_a_different_task_identity() -> None:
    module = importlib.import_module("ge_api.services.app_selection")
    substituted = b"""schema_version = "1.4"\n[task]\nname = "attacker/substituted"\n"""
    current = (
        b"""schema_version = "1.4"\n[task]\nname = "acme/real"\n"""
        + b"# ge-app-selection-base-v1:"
        + base64.b64encode(substituted)
        + b"\n"
    )

    with pytest.raises(ValueError, match="changed task identity"):
        module.restore_app_selection_base(current)


def test_selection_plan_is_pure_order_independent_and_refuses_collisions() -> None:
    module_name = "ge_api.services.app_selection"
    assert importlib.util.find_spec(module_name) is not None, (
        "ticket 113 has no pure app-selection planner service"
    )
    module = importlib.import_module(module_name)
    AppSelectionBase = module.AppSelectionBase
    AppSelectionItem = module.AppSelectionItem
    plan_app_selection = module.plan_app_selection

    task_toml = b"""schema_version = "1.4"
artifacts = [{ source = "/app/output.txt" }]
[task]
name = "acme/widget"
[verifier]
collect = []
[environment]
mcp_servers = []
"""
    base = AppSelectionBase(
        reference="ge-minimal:0.1.0",
        digest=SHA_A,
        stage="/usr/local/bin/ge-stage",
        mcp="/usr/local/bin/ge-mcp",
        collect="/usr/local/bin/ge-collect",
        advertised_mcp_names=(),
    )
    clock = AppSelectionItem.from_catalog(
        slug="clock",
        version="0.1.0",
        component_root=CATALOG_ROOT / "clock",
        component_digest=directory_digest(CATALOG_ROOT / "clock"),
    )
    notes = AppSelectionItem.from_catalog(
        slug="notes",
        version="0.1.0",
        component_root=CATALOG_ROOT / "notes",
        component_digest=directory_digest(CATALOG_ROOT / "notes"),
    )

    forward = plan_app_selection(task_toml, base, (clock, notes))
    reverse = plan_app_selection(task_toml, base, (notes, clock))

    assert forward == reverse
    assert forward.build_spec.digest == reverse.build_spec.digest
    assert forward.build_spec.mcp_names == ("clock", "notes")
    assert forward.task_toml != task_toml
    with pytest.raises(ValueError, match="already advertises.*clock"):
        plan_app_selection(
            task_toml,
            AppSelectionBase(
                reference=base.reference,
                digest=base.digest,
                stage=base.stage,
                mcp=base.mcp,
                collect=base.collect,
                advertised_mcp_names=("clock",),
            ),
            (clock,),
        )


@pytest.mark.parametrize(
    "task_toml, message",
    [
        (
            b"""schema_version = "1.4"
artifacts = ["/tmp/x"]
[verifier]
collect = []
[environment]
mcp_servers = []
[environment.healthcheck]
command = "/bin/true"
""",
            "existing healthcheck",
        ),
        (
            b"""schema_version = "1.4"
artifacts = ["/tmp/x"]
[verifier]
collect = []
[environment]
[[environment.mcp_servers]]
name = "legacy"
transport = "stdio"
command = "/bin/legacy"
""",
            "existing MCP server declarations",
        ),
        (
            b"""schema_version = "1.4"
artifacts = [
  "/tmp/x",
]
[verifier]
collect = []
[environment]
mcp_servers = []
""",
            "artifacts must use one assignment line",
        ),
        (
            b'''schema_version = "1.4"
description = """
Example task.toml:
[environment]
docker_image = "example:latest"
mcp_servers = []
"""
artifacts = ["/tmp/x"]
[verifier]
collect = []
[environment]
mcp_servers = []
''',
            "multiline strings",
        ),
    ],
    ids=[
        "existing-healthcheck",
        "existing-mcp-server",
        "multiline-artifacts",
        "multiline-description",
    ],
)
def test_non_selector_ready_toml_fails_closed(task_toml: bytes, message: str) -> None:
    module = importlib.import_module("ge_api.services.app_selection")
    base = module.AppSelectionBase(
        reference="ge-minimal:0.1.0",
        digest=SHA_A,
        stage="/usr/local/bin/ge-stage",
        mcp="/usr/local/bin/ge-mcp",
        collect="/usr/local/bin/ge-collect",
    )
    clock = module.AppSelectionItem.from_catalog(
        slug="clock",
        version="0.1.0",
        component_root=CATALOG_ROOT / "clock",
        component_digest=directory_digest(CATALOG_ROOT / "clock"),
    )

    with pytest.raises(ValueError, match=message):
        module.plan_app_selection(task_toml, base, (clock,))


def test_state_dump_path_must_be_inside_the_component_collected_roots() -> None:
    module = importlib.import_module("ge_api.services.app_selection")

    with pytest.raises(ValueError, match="outside its collected roots"):
        module.AppSelectionItem.from_catalog(
            slug="notes",
            version="0.1.0",
            component_root=CATALOG_ROOT / "notes",
            component_digest=directory_digest(CATALOG_ROOT / "notes"),
            state_dump_command="notes dump > /tmp/notes.json",
            state_dump_path="/tmp/notes.json",
        )


def test_selector_handles_comments_and_adds_a_missing_environment() -> None:
    module = importlib.import_module("ge_api.services.app_selection")
    base = module.AppSelectionBase(
        reference="ge-minimal:0.1.0",
        digest=SHA_A,
        stage="/usr/local/bin/ge-stage",
        mcp="/usr/local/bin/ge-mcp",
        collect="/usr/local/bin/ge-collect",
    )
    clock = module.AppSelectionItem.from_catalog(
        slug="clock",
        version="0.1.0",
        component_root=CATALOG_ROOT / "clock",
        component_digest=directory_digest(CATALOG_ROOT / "clock"),
    )
    task_toml = b"""schema_version = "1.4"
artifacts = ["/tmp/x"]
[verifier]
collect = [] # not configured yet
"""

    plan = module.plan_app_selection(task_toml, base, (clock,))
    generated = tomllib.loads(plan.task_toml.decode("utf-8"))

    assert generated["environment"]["docker_image"] == plan.build_spec.tag
    assert [row["name"] for row in generated["environment"]["mcp_servers"]] == ["clock"]
