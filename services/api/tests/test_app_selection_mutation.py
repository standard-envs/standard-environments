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
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from ge_api.db.tables import (
    CatalogApp,
    CatalogAppCredential,
    DraftRevision,
    EnvironmentImage,
    EnvironmentImageContractCheck,
    ImageBuildSpec,
    ImageBuildSpecMcp,
    JobSubmission,
    RegistryComponent,
    Task,
)
from ge_api.main import create_app
from ge_api.services.bundles import ingest_bundle, task_toml_app_slugs
from ge_api.services.image_spec import directory_digest
from ge_api.testing import as_user
from ge_core.harbor.scaffold import build_task_scaffold, write_task_scaffold
from ge_core.models.catalog import (
    ComponentKind,
    ContractVerbStatus,
    ImageBuildStatus,
    ImageOrigin,
    McpTransport,
    SecurityReviewState,
)
from ge_core.ports.identity import Principal, Role

SHA_A = "sha256:" + "a" * 64
SHA_B = "sha256:" + "b" * 64
REPO_ROOT = Path(__file__).resolve().parents[3]
CATALOG_ROOT = REPO_ROOT / "catalog" / "mcp"


async def _approved_app(
    session,
    *,
    slug: str,
    stateful: bool = False,
    bind_component: bool = True,
    required_credential: bool = False,
) -> CatalogApp:
    """Create an approved app, optionally declaring one required secret."""
    component_root = CATALOG_ROOT / slug
    descriptor = tomllib.loads((component_root / "component.toml").read_text())
    app = CatalogApp(
        slug=slug,
        name=slug.title(),
        version=descriptor["version"],
        description=f"{slug} test app",
        source_repo_url=f"https://example.invalid/{slug}.git",
        source_commit="a" * 40,
        license="Apache-2.0",
        license_allows_commercial_redistribution=True,
        transport=McpTransport.STDIO,
        command="/usr/local/bin/ge-mcp",
        args=[slug],
        install_lines=[],
        is_stateful=stateful,
        state_dump_command=(
            f"{slug} dump > /.ge_state/{slug}/state.json" if stateful else None
        ),
        state_dump_path=(f"/.ge_state/{slug}/state.json" if stateful else None),
        review_state=SecurityReviewState.APPROVED,
        submitted_by="dev-contributor",
    )
    session.add(app)
    await session.flush()
    if required_credential:
        session.add(
            CatalogAppCredential(
                app_id=app.app_id,
                env_var="LEDGER_TOKEN",
                description="Required per-run token",
                required=True,
                third_party_api=True,
            )
        )
        await session.flush()
    if bind_component:
        session.add(
            RegistryComponent(
                kind=ComponentKind.CATALOG_APP,
                org="ge",
                name=slug,
                version=app.version,
                digest=directory_digest(component_root),
                publisher_id="dev-contributor",
                app_id=app.app_id,
                review_state=SecurityReviewState.APPROVED,
            )
        )
        await session.flush()
    return app


async def _certified_base(
    session,
    *,
    origin: ImageOrigin = ImageOrigin.PLATFORM,
    reference: str = "ge-minimal:0.1.0",
    resolved_digest: str = SHA_A,
) -> EnvironmentImage:
    checked_at = datetime.now(UTC)
    repository, _, tag = reference.partition(":")
    image = EnvironmentImage(
        reference=reference,
        repository=repository,
        tag=tag or "latest",
        resolved_digest=resolved_digest,
        image_origin=origin,
        contract_version="1",
        contract_checked_at=checked_at,
        contract_ok=True,
    )
    session.add(image)
    await session.flush()
    paths = {
        "entrypoint": "/usr/local/bin/ge-entrypoint",
        "stage": "/usr/local/bin/ge-stage",
        "mcp": "/usr/local/bin/ge-mcp",
        "collect": "/usr/local/bin/ge-collect",
        "import": "/usr/local/bin/ge-import",
    }
    session.add_all(
        EnvironmentImageContractCheck(
            image_id=image.image_id,
            verb=verb,
            status=ContractVerbStatus.OK,
            verb_path=path,
            checked_at=checked_at,
        )
        for verb, path in paths.items()
    )
    await session.flush()
    return image


async def _draft(client, users, *, name: str) -> dict:
    response = await client.post(
        "/drafts",
        headers=as_user(users["contributor"]),
        json={"org": "app-selection", "name": name},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _read(client, users, draft_id: str, path: str) -> tuple[str, str]:
    response = await client.get(
        f"/drafts/{draft_id}/files/{path}",
        headers=as_user(users["contributor"]),
    )
    assert response.status_code == 200, response.text
    return response.json()["content"], response.json()["revision_id"]


def test_app_selection_route_is_explicit_in_openapi() -> None:
    document = create_app().openapi()

    assert "/drafts/{draft_id}/apps" in document["paths"], (
        "ticket 113 has no app-selection mutation route"
    )
    operation = document["paths"]["/drafts/{draft_id}/apps"]["put"]
    assert operation["responses"]["202"]["content"]["application/json"]["schema"]
    assert set(operation["responses"]) >= {"202", "401", "404", "409", "422", "503"}


async def test_public_task_toml_write_rejects_reserved_selection_metadata(
    client, session, users
) -> None:
    draft = await _draft(client, users, name="reserved-marker")
    content, _ = await _read(client, users, draft["draft_id"], "task.toml")

    response = await client.put(
        f"/drafts/{draft['draft_id']}/files/task.toml",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "content": content + "\n# ge-app-selection-base-v1:YQ==\n",
        },
    )

    assert response.status_code == 422, response.text
    assert "reserved app-selection metadata" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft["draft_id"])
        )
        == 1
    )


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


async def test_deselect_fails_closed_when_inverse_marker_was_removed(
    client, session, users
) -> None:
    app = await _approved_app(session, slug="clock")
    base = await _certified_base(session)
    draft = await _draft(client, users, name="missing-inverse-marker")
    selected = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
        },
    )
    assert selected.status_code == 202, selected.text
    selected_revision = selected.json()["draft"]["current"]["revision_id"]
    generated, _ = await _read(client, users, draft["draft_id"], "task.toml")
    without_marker = "\n".join(
        line
        for line in generated.splitlines()
        if not line.startswith("# ge-app-selection-base-v1:")
    )
    edited = await client.put(
        f"/drafts/{draft['draft_id']}/files/task.toml",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": selected_revision,
            "content": without_marker + "\n",
        },
    )
    assert edited.status_code == 200, edited.text

    deselected = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": edited.json()["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [],
        },
    )

    assert deselected.status_code == 422, deselected.text
    assert "inverse metadata is missing" in deselected.json()["detail"]
    workspace = await client.get(
        f"/drafts/{draft['draft_id']}/workspace",
        headers=as_user(users["contributor"]),
    )
    assert workspace.status_code == 200, workspace.text
    assert workspace.json()["app_slugs"] == ["clock"]


async def test_new_draft_is_selector_ready_without_a_task_local_dockerfile(
    client, users
) -> None:
    draft = await _draft(client, users, name="selector-ready")
    tree = await client.get(
        f"/drafts/{draft['draft_id']}/tree",
        headers=as_user(users["contributor"]),
    )
    assert tree.status_code == 200, tree.text
    paths = {entry["path"] for entry in tree.json()["entries"]}

    assert "environment/Dockerfile" not in paths, (
        "new app-selection drafts must use a dynamically composed image"
    )
    task_toml = tomllib.loads(
        (await _read(client, users, draft["draft_id"], "task.toml"))[0]
    )
    assert task_toml["environment"]["docker_image"] == "ge-minimal:0.1.0"
    assert task_toml["environment"]["mcp_servers"] == []


async def test_selection_appends_once_and_deselect_restores_base_bytes(
    client, session, users
) -> None:
    app = await _approved_app(session, slug="clock")
    base = await _certified_base(session)
    draft = await _draft(client, users, name="inverse")
    original_task_toml, _ = await _read(client, users, draft["draft_id"], "task.toml")

    selected = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )

    assert selected.status_code == 202, selected.text
    body = selected.json()
    current = body["draft"]["current"]
    assert current["sequence"] == 2
    assert body["selection"]["app_slugs"] == ["clock"]
    assert body["build"]["status"] == "pending"
    assert body["build"]["spec_digest"].startswith("sha256:")
    assert body["build"]["image"] == (
        "ge-composed:" + body["build"]["spec_digest"][7:39]
    )
    generated, revision_id = await _read(client, users, draft["draft_id"], "task.toml")
    assert revision_id == current["revision_id"]
    assert 'name = "clock"' in generated
    assert 'command = "/usr/local/bin/ge-mcp"' in generated
    assert 'args = ["clock"]' in generated
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft["draft_id"])
        )
        == 2
    )
    spec = await session.scalar(
        sa.select(ImageBuildSpec).where(
            ImageBuildSpec.spec_digest == body["build"]["spec_digest"]
        )
    )
    assert spec is not None
    binding = await session.scalar(
        sa.select(ImageBuildSpecMcp).where(ImageBuildSpecMcp.spec_id == spec.spec_id)
    )
    assert binding is not None
    assert binding.name == "clock"
    assert binding.content_digest == directory_digest(CATALOG_ROOT / "clock")
    assert binding.position == 0
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == "image_build")
        )
        == 1
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0

    identical_draft = await _draft(client, users, name="identical-selection")
    identical = await client.put(
        f"/drafts/{identical_draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": identical_draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )
    assert identical.status_code == 202, identical.text
    assert identical.json()["build"]["spec_digest"] == body["build"]["spec_digest"]
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ImageBuildSpec))
        == 1
    )
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == "image_build")
        )
        == 1
    )

    spec.status = ImageBuildStatus.BUILT
    spec.built_image_id = base.image_id
    await session.flush()
    cached_draft = await _draft(client, users, name="built-cache-hit")
    cached = await client.put(
        f"/drafts/{cached_draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": cached_draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )
    assert cached.status_code == 202, cached.text
    assert cached.json()["build"]["status"] == "ready"
    await session.refresh(spec)
    assert spec.status is ImageBuildStatus.BUILT
    assert spec.built_image_id == base.image_id
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == "image_build")
        )
        == 1
    )

    retry = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": current["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )
    assert retry.status_code == 202, retry.text
    assert retry.json()["draft"]["current"]["revision_id"] == current["revision_id"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == "image_build")
        )
        == 1
    )

    deselected = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": current["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [],
            "wire_state_dumps": True,
        },
    )
    assert deselected.status_code == 202, deselected.text
    reverted = deselected.json()
    assert reverted["draft"]["current"]["sequence"] == 3
    assert (
        reverted["draft"]["current"]["manifest_digest"]
        == (draft["current"]["manifest_digest"])
    )
    assert (
        reverted["draft"]["current"]["harbor_digest"]
        == (draft["current"]["harbor_digest"])
    )
    assert reverted["build"] == {
        "status": "ready",
        "spec_digest": None,
        "image": "ge-minimal:0.1.0",
        "error": None,
    }
    assert (await _read(client, users, draft["draft_id"], "task.toml"))[0] == (
        original_task_toml
    )
    assert await session.scalar(sa.select(sa.func.count()).select_from(Task)) == 0


async def test_certified_base_image_choices_are_filtered_by_origin(
    client, session, users
) -> None:
    certified = await _certified_base(session)
    imported = await _certified_base(
        session,
        origin=ImageOrigin.IMPORTED,
        reference="corpus-base:1.0.0",
        resolved_digest=SHA_B,
    )
    uncertified = EnvironmentImage(
        reference="ge-uncertified:0.1.0",
        repository="ge-uncertified",
        tag="0.1.0",
        resolved_digest=SHA_B,
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(uncertified)
    await session.flush()

    response = await client.get(
        "/app-catalog/base-images?origin=platform",
        headers=as_user(users["contributor"]),
    )

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert "x-dev-user" in response.headers["vary"].lower()
    assert response.json() == {
        "items": [
            {
                "image_id": str(certified.image_id),
                "reference": "ge-minimal:0.1.0",
                "origin": "platform",
            }
        ]
    }
    assert str(imported.image_id) not in response.text
    assert str(uncertified.image_id) not in response.text

    imported_choices = await client.get(
        "/app-catalog/base-images?origin=imported",
        headers=as_user(users["contributor"]),
    )
    assert imported_choices.status_code == 200, imported_choices.text
    assert imported_choices.json() == {"items": []}

    invalid_origin = await client.get(
        "/app-catalog/base-images?origin=invalid",
        headers=as_user(users["contributor"]),
    )
    assert invalid_origin.status_code == 422
    assert invalid_origin.json() == {
        "code": "request_validation",
        "detail": "request validation failed",
        "current_revision_id": None,
    }
    assert invalid_origin.headers["cache-control"] == "private, no-store"

    app = await _approved_app(session, slug="clock")
    draft = await _draft(client, users, name="imported-base-refused")
    refused = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(imported.image_id),
            "app_ids": [str(app.app_id)],
        },
    )
    assert refused.status_code == 422, refused.text
    assert "not certified for app selection" in refused.json()["detail"]


async def test_generation_is_contract_derived_and_state_dumps_are_ordered(
    client, session, users
) -> None:
    notes = await _approved_app(session, slug="notes", stateful=True)
    clock = await _approved_app(session, slug="clock", stateful=True)
    base = await _certified_base(session)
    draft = await _draft(client, users, name="stateful")

    response = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(notes.app_id), str(clock.app_id)],
            "wire_state_dumps": True,
        },
    )

    assert response.status_code == 202, response.text
    generated = tomllib.loads(
        (await _read(client, users, draft["draft_id"], "task.toml"))[0]
    )
    assert generated["environment"]["healthcheck"]["command"] == (
        "/usr/local/bin/ge-stage"
    )
    assert [row["name"] for row in generated["environment"]["mcp_servers"]] == [
        "clock",
        "notes",
    ]
    assert [row["command"] for row in generated["verifier"]["collect"]] == [
        "clock dump > /.ge_state/clock/state.json",
        "notes dump > /.ge_state/notes/state.json",
        "/usr/local/bin/ge-collect",
    ]
    assert any(
        artifact == "/tmp/ge_final.tar.gz"
        or (
            isinstance(artifact, dict)
            and artifact.get("source") == "/tmp/ge_final.tar.gz"
        )
        for artifact in generated["artifacts"]
    )
    assert generated["ge"]["app_slugs"] == ["clock", "notes"]
    workspace = await client.get(
        f"/drafts/{draft['draft_id']}/workspace",
        headers=as_user(users["contributor"]),
    )
    assert workspace.status_code == 200, workspace.text
    assert workspace.json()["app_slugs"] == ["clock", "notes"]
    assert workspace.json()["base_image_id"] == str(base.image_id)


async def test_stateful_app_dump_must_reference_its_declared_artifact_path(
    client, session, users
) -> None:
    app = await _approved_app(session, slug="notes", stateful=True)
    app.state_dump_path = "/.ge_state/notes/reviewed-state.json"
    await session.flush()
    base = await _certified_base(session)
    draft = await _draft(client, users, name="invalid-state-dump")

    response = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )

    assert response.status_code == 422, response.text
    assert "state dump path" in response.json()["detail"]
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft["draft_id"])
        )
        == 1
    )


async def test_required_secret_app_selection_fails_closed_with_typed_refusal(
    client, session, users
) -> None:
    app = await _approved_app(session, slug="clock", required_credential=True)
    base = await _certified_base(session)
    draft = await _draft(client, users, name="required-secret")
    catalog = await client.get("/catalog/apps", headers=as_user(users["contributor"]))
    assert catalog.status_code == 200, catalog.text
    listed = next(
        row for row in catalog.json()["items"] if row["app_id"] == str(app.app_id)
    )
    assert listed["credentials"] == [
        {
            "env_var": "LEDGER_TOKEN",
            "description": "Required per-run token",
            "required": True,
            "third_party_api": True,
        }
    ]

    response = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )

    assert response.status_code == 422, response.text
    assert response.json() == {
        "code": "required_app_credentials_unsupported",
        "detail": "apps requiring credentials cannot be selected yet",
        "current_revision_id": None,
    }
    assert "LEDGER_TOKEN" not in response.text
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft["draft_id"])
        )
        == 1
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ImageBuildSpec))
        == 0
    )


async def test_stale_hidden_unbound_or_uncertified_selection_writes_nothing(
    client, session, users
) -> None:
    approved = await _approved_app(session, slug="clock")
    unbound = await _approved_app(session, slug="notes", bind_component=False)
    base = await _certified_base(session)
    uncertified = EnvironmentImage(
        reference="ge-uncertified:0.1.0",
        repository="ge-uncertified",
        tag="0.1.0",
        resolved_digest=SHA_B,
        image_origin=ImageOrigin.PLATFORM,
    )
    session.add(uncertified)
    await session.flush()
    draft = await _draft(client, users, name="refusals")
    endpoint = f"/drafts/{draft['draft_id']}/apps"
    common = {
        "expected_revision_id": draft["current"]["revision_id"],
        "base_image_id": str(base.image_id),
        "app_ids": [str(approved.app_id)],
        "wire_state_dumps": True,
    }

    hidden = await client.put(endpoint, headers=as_user(users["reviewer"]), json=common)
    assert hidden.status_code == 404
    for app_ids, base_id in (
        ([str(unbound.app_id)], base.image_id),
        ([str(approved.app_id)], uncertified.image_id),
    ):
        refused = await client.put(
            endpoint,
            headers=as_user(users["contributor"]),
            json={**common, "app_ids": app_ids, "base_image_id": str(base_id)},
        )
        assert refused.status_code in {404, 422}
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(DraftRevision)
            .where(DraftRevision.draft_id == draft["draft_id"])
        )
        == 1
    )
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(ImageBuildSpec))
        == 0
    )

    winner = await client.put(
        endpoint, headers=as_user(users["contributor"]), json=common
    )
    assert winner.status_code == 202, winner.text
    stale = await client.put(
        endpoint,
        headers=as_user(users["contributor"]),
        json={**common, "app_ids": []},
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "revision_conflict"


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


async def test_app_slugs_stays_derived_from_the_selected_bundle(
    session, users, bundle_storage, tmp_path: Path
) -> None:
    module = importlib.import_module("ge_api.services.app_selection")
    root = tmp_path / "derived-slugs"
    write_task_scaffold(
        build_task_scaffold(org="derived", name="selected-apps"),
        root,
    )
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
    notes = module.AppSelectionItem.from_catalog(
        slug="notes",
        version="0.1.0",
        component_root=CATALOG_ROOT / "notes",
        component_digest=directory_digest(CATALOG_ROOT / "notes"),
    )
    task_toml_path = root / "task.toml"
    plan = module.plan_app_selection(task_toml_path.read_bytes(), base, (notes, clock))
    task_toml_path.write_bytes(plan.task_toml)

    result = await ingest_bundle(
        session,
        bundle_storage,
        Principal(user_id=users["contributor"], role=Role.CONTRIBUTOR),
        root,
    )

    assert plan.app_slugs == ("clock", "notes")
    assert task_toml_app_slugs(plan.task_toml.decode("utf-8")) == plan.app_slugs
    assert result.task.app_slugs == list(plan.app_slugs)
    assert await session.scalar(
        sa.select(Task.app_slugs).where(Task.task_id == result.task.task_id)
    ) == list(plan.app_slugs)


async def test_an_image_build_is_refused_on_a_deployment_without_a_docker_worker(
    client, api_app, session, users
) -> None:
    """Second review P2: the build queued on docker and never ran on the hosted VM."""
    from ge_api.testing import allow_only_lanes

    app = await _approved_app(session, slug="clock")
    base = await _certified_base(session)
    draft = await _draft(client, users, name="lane-refused-build")
    allow_only_lanes(api_app, "gcpbatch")

    selected = await client.put(
        f"/drafts/{draft['draft_id']}/apps",
        headers=as_user(users["contributor"]),
        json={
            "expected_revision_id": draft["current"]["revision_id"],
            "base_image_id": str(base.image_id),
            "app_ids": [str(app.app_id)],
            "wire_state_dumps": True,
        },
    )

    assert selected.status_code == 409, selected.text
    assert selected.json()["code"] == "lane_refused"
    assert (
        await session.scalar(
            sa.select(sa.func.count())
            .select_from(JobSubmission)
            .where(JobSubmission.kind == "image_build")
        )
        == 0
    )
