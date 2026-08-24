"""Ticket 113 catalog metadata and privacy contract tracers."""

from __future__ import annotations

import test_app_selection_mutation as mutation_tests

from ge_api.db.tables import (
    CatalogApp,
    CatalogAppCredential,
    CatalogAppDomain,
    CatalogAppTool,
)
from ge_api.main import create_app
from ge_api.testing import as_user
from ge_core.models.catalog import McpTransport, SecurityReviewState

_selection_and_inverse = (
    mutation_tests.test_selection_appends_once_and_deselect_restores_base_bytes
)
_generated_contract = (
    mutation_tests.test_generation_is_contract_derived_and_state_dumps_are_ordered
)
_stable_spec = (
    mutation_tests.test_selection_plan_is_pure_order_independent_and_refuses_collisions
)
_derived_app_slugs = (
    mutation_tests.test_app_slugs_stays_derived_from_the_selected_bundle
)


def test_catalog_openapi_requires_selector_metadata() -> None:
    document = create_app().openapi()
    schema = document["components"]["schemas"]["CatalogAppRead"]

    assert {"domains", "tools", "credentials"} <= set(schema["required"])
    assert schema["properties"]["domains"]["items"] == {"type": "string"}
    assert schema["properties"]["tools"]["items"] == {
        "$ref": "#/components/schemas/CatalogAppToolRead"
    }
    assert schema["properties"]["credentials"]["items"] == {
        "$ref": "#/components/schemas/CatalogAppCredentialRead"
    }


async def _catalog_app(
    session,
    *,
    slug: str,
    review_state: SecurityReviewState = SecurityReviewState.APPROVED,
    stateful: bool = False,
) -> CatalogApp:
    app = CatalogApp(
        slug=slug,
        name=slug.replace("-", " ").title(),
        version="1.0.0",
        description=f"{slug} test app",
        source_repo_url=f"https://example.invalid/{slug}.git",
        source_commit="a" * 40,
        license="Apache-2.0",
        license_allows_commercial_redistribution=True,
        transport=McpTransport.STDIO,
        command="/usr/local/bin/ge-mcp",
        args=[slug],
        image_ref=f"registry.invalid/{slug}:1.0.0",
        install_lines=[f"COPY {slug} /opt/ge/mcp/{slug}"],
        is_stateful=stateful,
        state_dump_command=(
            f"{slug} dump > /.ge_state/{slug}.json" if stateful else None
        ),
        state_dump_path=(f"/.ge_state/{slug}.json" if stateful else None),
        review_state=review_state,
        submitted_by="dev-contributor",
    )
    session.add(app)
    await session.flush()
    session.add_all(
        [
            CatalogAppDomain(app_id=app.app_id, domain="accounting"),
            CatalogAppTool(
                app_id=app.app_id,
                name="erase-ledger",
                description="Deletes ledger rows",
                is_destructive=True,
            ),
            CatalogAppCredential(
                app_id=app.app_id,
                env_var="LEDGER_TOKEN",
                description="Per-run API token",
                required=True,
                third_party_api=True,
            ),
        ]
    )
    await session.flush()
    return app


async def test_catalog_selector_metadata_is_complete_without_leaking_unapproved_apps(
    client, session, users
) -> None:
    approved = await _catalog_app(session, slug="ledger")
    hidden = await _catalog_app(
        session,
        slug="unreviewed-canary",
        review_state=SecurityReviewState.SUBMITTED,
    )

    response = await client.get(
        "/catalog/apps?domain=accounting",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert [item["app_id"] for item in response.json()["items"]] == [
        str(approved.app_id)
    ]
    assert str(hidden.app_id) not in response.text
    item = response.json()["items"][0]
    assert item["domains"] == ["accounting"]
    assert item["tools"] == [
        {
            "name": "erase-ledger",
            "description": "Deletes ledger rows",
            "is_destructive": True,
        }
    ]
    assert item["credentials"] == [
        {
            "env_var": "LEDGER_TOKEN",
            "description": "Per-run API token",
            "required": True,
            "third_party_api": True,
        }
    ]


async def test_catalog_metadata_is_deterministic_across_create_review_and_admin_list(
    client, users
) -> None:
    body = {
        "slug": "calendar",
        "name": "Calendar",
        "version": "1.0.0",
        "source_repo_url": "https://example.invalid/calendar.git",
        "source_commit": "c" * 40,
        "license": "Apache-2.0",
        "license_allows_commercial_redistribution": True,
        "transport": "stdio",
        "command": "/usr/local/bin/calendar-mcp",
        "domains": ["productivity", "accounting", "productivity"],
        "tools": [
            {"name": "write", "is_destructive": True},
            {"name": "read", "is_destructive": False},
        ],
        "credentials": [
            {
                "env_var": "WRITE_TOKEN",
                "required": False,
                "third_party_api": True,
            },
            {
                "env_var": "API_TOKEN",
                "required": True,
                "third_party_api": False,
            },
        ],
    }

    created = await client.post(
        "/catalog/apps",
        headers=as_user(users["contributor"]),
        json=body,
    )

    assert created.status_code == 201, created.text
    assert created.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in created.headers["vary"].lower()
    item = created.json()
    assert item["domains"] == ["accounting", "productivity"]
    assert [tool["name"] for tool in item["tools"]] == ["read", "write"]
    assert [credential["env_var"] for credential in item["credentials"]] == [
        "API_TOKEN",
        "WRITE_TOKEN",
    ]

    hidden = await client.get(
        "/catalog/apps",
        headers=as_user(users["contributor"]),
    )
    admin = await client.get(
        "/catalog/apps?review_state=submitted",
        headers=as_user(users["admin"]),
    )
    assert hidden.json()["items"] == []
    assert [row["app_id"] for row in admin.json()["items"]] == [item["app_id"]]
    assert admin.json()["items"][0]["credentials"] == item["credentials"]
    assert admin.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in admin.headers["vary"].lower()

    reviewed = await client.post(
        f"/catalog/apps/{item['app_id']}/review"
        "?review_state=approved&image_ref=registry.invalid/calendar:1.0.0",
        headers=as_user(users["admin"]),
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["domains"] == item["domains"]
    assert reviewed.json()["tools"] == item["tools"]
    assert reviewed.json()["credentials"] == item["credentials"]
    assert reviewed.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in reviewed.headers["vary"].lower()

    visible = await client.get(
        "/catalog/apps",
        headers=as_user(users["contributor"]),
    )
    assert [row["app_id"] for row in visible.json()["items"]] == [item["app_id"]]
    assert visible.json()["items"][0]["tools"] == item["tools"]


async def test_component_catalog_is_private_and_varies_by_principal(
    client, users
) -> None:
    created = await client.post(
        "/catalog/components",
        headers=as_user(users["contributor"]),
        json={
            "kind": "reward_function",
            "org": "acme",
            "name": "private-reward",
            "version": "1.0.0",
            "digest": "sha256:" + "d" * 64,
        },
    )
    assert created.status_code == 201, created.text

    owner = await client.get(
        "/catalog/components",
        headers=as_user(users["contributor"]),
    )
    other = await client.get(
        "/catalog/components",
        headers=as_user(users["reviewer"]),
    )

    component_id = created.json()["component_id"]
    assert [item["component_id"] for item in owner.json()["items"]] == [component_id]
    assert component_id not in other.text
    for response in (owner, other):
        assert response.headers.get("cache-control") == "private, no-store"
        assert response.headers.get("vary", "").lower() == "x-dev-user"


async def test_selection_writes_declaration_and_component_binding(
    client, session, users
) -> None:
    await _selection_and_inverse(client, session, users)


async def test_deselect_is_a_clean_inverse(client, session, users) -> None:
    await _selection_and_inverse(client, session, users)


async def test_generated_toml_includes_collect_and_healthcheck(
    client, session, users
) -> None:
    await _generated_contract(client, session, users)


async def test_stateful_app_wires_its_state_dump(client, session, users) -> None:
    await _generated_contract(client, session, users)


def test_selection_produces_a_stable_build_spec_digest() -> None:
    _stable_spec()


async def test_app_slugs_stays_derived(
    session, users, bundle_storage, tmp_path
) -> None:
    await _derived_app_slugs(session, users, bundle_storage, tmp_path)
