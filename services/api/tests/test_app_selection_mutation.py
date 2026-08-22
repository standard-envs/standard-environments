"""Ticket 113 RED tracers for bundle-native app selection.

New drafts are selector-ready: they name the certified minimal image and carry
no task-local Dockerfile. Apps declaring required credentials remain visible but
selection fails closed until a separate app-credential domain exists.
"""

from __future__ import annotations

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
    JobSubmission,
    RegistryComponent,
    Task,
)
from ge_api.main import create_app
from ge_api.services.image_spec import directory_digest
from ge_api.testing import as_user
from ge_core.models.catalog import (
    ComponentKind,
    ContractVerbStatus,
    ImageOrigin,
    McpTransport,
    SecurityReviewState,
)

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


async def _certified_base(session) -> EnvironmentImage:
    checked_at = datetime.now(UTC)
    image = EnvironmentImage(
        reference="ge-minimal:0.1.0",
        repository="ge-minimal",
        tag="0.1.0",
        resolved_digest=SHA_A,
        image_origin=ImageOrigin.PLATFORM,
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
