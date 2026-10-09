"""Binary ZIP contracts and configured source intake admission."""

import io
import json
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from starlette.requests import Request

from ge_api.db.tables.skill2env import Skill2EnvSource
from ge_api.routers import skill2env
from ge_api.testing import as_user
from ge_core.config import GcpBatchSettings, Skill2EnvSettings, StorageSettings
from ge_core.plugins.skill2env import sources
from ge_core.ports.identity import Principal, Role

REFUSALS = ["disabled", "gcpbatch", "hosted", "gcs", "Local", "LOCAL"]


def _configure(api_app, tmp_path, refusal=None):
    """Set local intake configuration or remove one required admission condition."""
    services = api_app.state.services
    settings = services.settings.model_copy(
        update={
            "data_dir": tmp_path / "data",
            "environment_name": refusal
            if refusal in {"hosted", "Local", "LOCAL"}
            else "local",
            "skill2env": Skill2EnvSettings(
                enabled=refusal != "disabled",
                backend="gcpbatch" if refusal == "gcpbatch" else "docker",
            ),
            "storage": StorageSettings(
                backend="gcs" if refusal == "gcs" else "local",
                bucket="test-cas",
                project="test-project",
                signing_service_account="test-signer@example.com",
            ),
        }
    )
    configured = replace(services, settings=settings)
    api_app.state.services = configured
    return configured


def _zip(files):
    """Encode regular skill files in a real compressed upload archive."""
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return output.getvalue()


def _configure_gcp(api_app, tmp_path):
    """Model the configured disposable-VM estate with credential-free test names."""
    services = _configure(api_app, tmp_path)
    image = "registry.example/runner@sha256:" + "a" * 64
    settings = services.settings.model_copy(
        update={
            "skill2env": Skill2EnvSettings(
                enabled=True,
                backend="gcpbatch",
                generator_image=image,
                validation_image=image,
                codex_image=image,
                generation_service_account="generation@test-project.iam.gserviceaccount.com",
                validation_service_account="validation@test-project.iam.gserviceaccount.com",
                isolation_policy_version="1",
            ),
            "gcpbatch": GcpBatchSettings(
                project="test-project",
                region="us-east1",
                bucket="test-runs",
                runner_service_account="runner@example.com",
                worker_service_account="worker@example.com",
                runner_image=image,
                egress_sidecar_image=image,
                network="ge-batch-vpc",
                subnetwork="ge-batch-subnet",
            ),
            "storage": StorageSettings(
                backend="gcs",
                bucket="test-cas",
                project="test-project",
                signing_service_account="signer@example.com",
            ),
        }
    )
    configured = replace(services, settings=settings)
    api_app.state.services = configured
    return configured


def _registry_config(settings, case):
    """Use production Artifact Registry hosts with one matching boundary removed."""
    field, _, state = case.partition("_")
    image = "us-east1-docker.pkg.dev/test-project/ge/image@sha256:" + "a" * 64
    changes = {"registry_host": "us-east1-docker.pkg.dev"}
    if state == "missing":
        changes["registry_host"] = None
    elif state == "mismatch":
        changes["registry_host"] = "us-west1-docker.pkg.dev"
    if field == "sidecar":
        changes["egress_sidecar_image"] = image
    settings = settings.model_copy(
        update={"gcpbatch": settings.gcpbatch.model_copy(update=changes)}
    )
    if field == "codex":
        settings = settings.model_copy(
            update={
                "skill2env": settings.skill2env.model_copy(
                    update={"codex_image": image}
                )
            }
        )
    return settings


def _observe_boundaries(monkeypatch, storage):
    """Observe all intake previews, row writes, and CAS writes without external I/O."""
    previews = [AsyncMock(return_value=[]) for _ in range(3)]
    for name, preview in zip(
        ("preview_github", "preview_upload", "preview_skillhub"), previews, strict=True
    ):
        monkeypatch.setattr(sources, name, preview)
    rows = AsyncMock(return_value=[])
    cas = AsyncMock(wraps=storage.put_dir_layered)
    monkeypatch.setattr(skill2env, "store_sources", rows)
    monkeypatch.setattr(storage, "put_dir_layered", cas)
    return [*previews, rows, cas]


@pytest.mark.parametrize("refusal", REFUSALS)
@pytest.mark.parametrize("route", ["github", "upload", "skillhub"])
async def test_source_admission_refuses_every_write_path_before_preview(
    client, api_app, users, bundle_storage, tmp_path, monkeypatch, refusal, route
):
    """Disabled and incomplete configurations refuse intake before persistence."""
    services = _configure(api_app, tmp_path, refusal)
    boundaries = _observe_boundaries(monkeypatch, bundle_storage)
    kwargs = (
        {"content": b"unread ZIP bytes"}
        if route == "upload"
        else {"json": {"url": "https://github.com/demo/skill"}}
        if route == "github"
        else {"json": {"path": "demo"}}
    )
    response = await client.post(
        f"/skill2env/sources/{route}", headers=as_user("dev-contributor"), **kwargs
    )
    assert response.status_code == 409, response.text
    for boundary in boundaries:
        boundary.assert_not_awaited()
    assert not (services.settings.bundle_root / "skill2env-intake").exists()


@pytest.mark.parametrize(
    "missing",
    [
        "enabled",
        "phase_images",
        "mutable_phase_image",
        "isolation_policy_version",
        "identities",
        "estate",
        "sidecar",
        "network",
        "subnetwork",
        "gcs",
        "sidecar_missing",
        "sidecar_mismatch",
        "codex_missing",
        "codex_mismatch",
    ],
)
@pytest.mark.parametrize("route", ["github", "upload", "skillhub"])
async def test_incomplete_gcp_intake_refuses_before_preview_or_persistence(
    client, api_app, users, bundle_storage, tmp_path, monkeypatch, missing, route
):
    """Refuse incomplete hosted estate, isolation or persistence before writes."""
    services = _configure_gcp(api_app, tmp_path)
    settings = services.settings
    if missing.startswith(("sidecar_", "codex_")):
        settings = _registry_config(settings, missing)
    elif missing == "phase_images":
        settings = settings.model_copy(
            update={
                "skill2env": settings.skill2env.model_copy(
                    update={"generator_image": None, "validation_image": None}
                ),
                "gcpbatch": settings.gcpbatch.model_copy(update={"runner_image": None}),
            }
        )
    elif missing == "mutable_phase_image":
        settings = settings.model_copy(
            update={
                "skill2env": settings.skill2env.model_copy(
                    update={"generator_image": "registry.example/runner:latest"}
                )
            }
        )
    elif missing == "identities":
        settings = settings.model_copy(
            update={
                "skill2env": settings.skill2env.model_copy(
                    update={
                        "generation_service_account": None,
                        "validation_service_account": None,
                    }
                ),
                "gcpbatch": settings.gcpbatch.model_copy(
                    update={"runner_service_account": None}
                ),
            }
        )
    elif missing in {"enabled", "isolation_policy_version"}:
        field = missing
        value = False if missing == "enabled" else None
        settings = settings.model_copy(
            update={"skill2env": settings.skill2env.model_copy(update={field: value})}
        )
    elif missing in {"estate", "sidecar", "network", "subnetwork"}:
        field = (
            "worker_service_account"
            if missing == "estate"
            else "egress_sidecar_image"
            if missing == "sidecar"
            else missing
        )
        settings = settings.model_copy(
            update={"gcpbatch": settings.gcpbatch.model_copy(update={field: None})}
        )
    else:
        settings = settings.model_copy(update={"storage": StorageSettings()})
    api_app.state.services = replace(services, settings=settings)
    boundaries = _observe_boundaries(monkeypatch, bundle_storage)
    kwargs = (
        {"content": b"unread ZIP"}
        if route == "upload"
        else {"json": {"url": "https://github.com/demo/skill"}}
        if route == "github"
        else {"json": {"path": "demo"}}
    )
    response = await client.post(
        f"/skill2env/sources/{route}", headers=as_user("dev-contributor"), **kwargs
    )
    assert response.status_code == 409, response.text
    for boundary in boundaries:
        boundary.assert_not_awaited()
    assert not (settings.bundle_root / "skill2env-intake").exists()


@pytest.mark.parametrize(
    "backend,missing",
    [
        ("gcpbatch", "network"),
        ("gcpbatch", "subnetwork"),
        ("gcpbatch", None),
        ("gcpbatch", "sidecar_missing"),
        ("gcpbatch", "sidecar_mismatch"),
        ("gcpbatch", "codex_missing"),
        ("gcpbatch", "codex_mismatch"),
        ("gcpbatch", "sidecar_matching"),
        ("gcpbatch", "codex_matching"),
        ("docker", "hosted"),
        ("docker", "gcs"),
        ("docker", "Local"),
        ("docker", "LOCAL"),
        ("docker", None),
    ],
)
async def test_conversion_readiness_matches_the_selected_runner(
    client, api_app, users, session, bundle_storage, tmp_path, backend, missing
):
    """Configuration and admission enforce the selected runner's boundaries."""
    from test_skill2env_portfolio import generated_task

    from ge_api.db.tables.skill2env import Skill2EnvGeneration, Skill2EnvTaskOrigin
    from ge_api.services.skill2env import Skill2EnvRefused, submit_generation
    from ge_api.testing import write_bundle
    from ge_core.plugins.skill2env.contracts import GenerationOptions

    services = _configure_gcp(api_app, tmp_path)
    settings = services.settings
    if backend == "docker":
        settings = settings.model_copy(
            update={
                "skill2env": settings.skill2env.model_copy(
                    update={"backend": "docker"}
                ),
                "environment_name": missing
                if missing in {"hosted", "Local", "LOCAL"}
                else "local",
                "storage": settings.storage
                if missing == "gcs"
                else StorageSettings(backend="local"),
            }
        )
    elif missing and missing.startswith(("sidecar_", "codex_")):
        settings = _registry_config(settings, missing)
    elif missing:
        settings = settings.model_copy(
            update={"gcpbatch": settings.gcpbatch.model_copy(update={missing: None})}
        )
    api_app.state.services = replace(services, settings=settings)
    task = await generated_task(session, users)
    task.archive_digest = (
        await bundle_storage.put_dir_layered(write_bundle(tmp_path / "task"))
    ).digest
    origin = await session.get(Skill2EnvTaskOrigin, task.task_id)
    generation = await session.get(Skill2EnvGeneration, origin.generation_id)
    response = await client.get("/skill2env/config", headers=as_user("dev-contributor"))
    assert response.status_code == 200, response.text
    ready = missing is None or missing.endswith("_matching")
    assert response.json()["enabled"] is ready
    with pytest.raises(
        Skill2EnvRefused,
        match=(
            "usable saved Codex"
            if ready
            else "matching registry host"
            if missing and missing.startswith(("sidecar_", "codex_"))
            else "local development environment"
            if missing in {"hosted", "Local", "LOCAL"}
            else "local task storage"
            if missing == "gcs"
            else "private Batch network"
            if missing
            else "usable saved Codex"
        ),
    ):
        await submit_generation(
            session,
            settings=settings,
            catalogs=None,
            secrets=None,
            owner_id="dev-contributor",
            source_id=generation.source_id,
            credential_id=uuid4(),
            options=GenerationOptions(),
            idempotency_key=uuid4().hex,
        )
    response = await client.post(
        f"/skill2env/tasks/{task.task_id}/revalidate",
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == (201 if ready else 409), response.text


@pytest.mark.parametrize("refusal", REFUSALS)
async def test_refused_upload_never_reads_stream_or_creates_spool(
    api_app, users, session, bundle_storage, tmp_path, monkeypatch, refusal
):
    """A real Request proves admission precedes stream access and spool creation."""
    services = _configure(api_app, tmp_path, refusal)
    boundaries = _observe_boundaries(monkeypatch, bundle_storage)
    receive = AsyncMock(return_value={"type": "http.request", "body": b"ZIP"})
    request = Request({"type": "http", "method": "POST", "path": "/"}, receive)
    stream = MagicMock(wraps=request.stream)
    body = AsyncMock(wraps=request.body)
    monkeypatch.setattr(request, "stream", stream)
    monkeypatch.setattr(request, "body", body)
    with pytest.raises(HTTPException) as caught:
        await skill2env.uploaded_source(
            request,
            Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR),
            session,
            bundle_storage,
            services,
            None,
        )
    assert caught.value.status_code == 409
    stream.assert_not_called()
    body.assert_not_awaited()
    receive.assert_not_awaited()
    for boundary in boundaries:
        boundary.assert_not_awaited()
    assert not (services.settings.bundle_root / "skill2env-intake").exists()


@pytest.mark.parametrize("refusal", REFUSALS)
async def test_catalog_search_remains_read_only_when_intake_is_refused(
    client, api_app, users, bundle_storage, tmp_path, monkeypatch, refusal
):
    """Catalog discovery remains available without creating source snapshots or rows."""
    _configure(api_app, tmp_path, refusal)
    boundaries = _observe_boundaries(monkeypatch, bundle_storage)
    search = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(sources, "search_skillhub", search)
    response = await client.get(
        "/skill2env/skillhub?q=python&limit=3&offset=2",
        headers=as_user("dev-contributor"),
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "total": 0, "limit": 3, "offset": 2}
    search.assert_awaited_once_with("python", 3, 2)
    for boundary in boundaries:
        boundary.assert_not_awaited()


@pytest.mark.parametrize("document", ["produced", "committed"])
def test_upload_openapi_declares_required_binary_zip(document):
    """Both API documents expose the required streamed ZIP payload."""
    if document == "produced":
        from ge_api.main import create_app

        schema = create_app().openapi()
    else:
        schema = json.loads((Path(__file__).parents[1] / "openapi.json").read_text())
    body = schema["paths"]["/skill2env/sources/upload"]["post"]["requestBody"]
    assert body["required"] is True
    assert body["content"]["application/zip"]["schema"] == {
        "type": "string",
        "format": "binary",
    }


@pytest.mark.parametrize(
    "backend,phase_images",
    [
        ("docker", "overrides"),
        ("gcpbatch", "overrides"),
        ("gcpbatch", None),
        ("gcpbatch", ""),
        ("gcpbatch", "ordinary"),
    ],
)
async def test_configured_zip_uses_real_preview_cas_and_owner_rows(
    client,
    api_app,
    users,
    session,
    bundle_storage,
    tmp_path,
    monkeypatch,
    backend,
    phase_images,
):
    """Both backends preserve real parsing, private snapshots and owner rows."""
    configure = _configure_gcp if backend == "gcpbatch" else _configure
    services = configure(api_app, tmp_path)
    if backend == "gcpbatch" and phase_images == "ordinary":
        services.settings.skill2env = Skill2EnvSettings(enabled=True)
    elif backend == "gcpbatch" and phase_images != "overrides":
        services.settings.skill2env.generator_image = phase_images
        services.settings.skill2env.validation_image = phase_images
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    files = {
        "first/SKILL.md": (
            "---\nname: first\ndescription: First skill\n---\nUse the notes.\n"
        ),
        "first/notes.txt": "Useful notes.\n",
        "second/SKILL.md": (
            "---\nname: second\ndescription: Second skill\n---\nDo the work.\n"
        ),
    }
    payload = _zip(files)
    responses = []
    for owner in ("dev-contributor", "dev-reviewer"):
        response = await client.post(
            "/skill2env/sources/upload",
            content=payload,
            headers={**as_user(owner), "Content-Type": "application/zip"},
        )
        assert response.status_code == 200, response.text
        responses.append(response.json()["items"])
    rows = list(await session.scalars(sa.select(Skill2EnvSource)))
    assert len(rows) == 4
    assert {
        owner: sum(row.owner_id == owner for row in rows) for owner in users.values()
    } == {
        owner: 2 if owner in {"dev-contributor", "dev-reviewer"} else 0
        for owner in users.values()
    }
    assert {row["source_id"] for row in responses[0]}.isdisjoint(
        row["source_id"] for row in responses[1]
    )
    assert [item["manifest_digest"] for item in responses[0]] == [
        item["manifest_digest"] for item in responses[1]
    ]
    assert sorted(row.snapshot["file_count"] for row in rows) == [1, 1, 2, 2]
    assert sum(row.snapshot["size_bytes"] for row in rows) == 2 * sum(
        len(text.encode()) for text in files.values()
    )
    for row in rows[:2]:
        destination = tmp_path / row.source_id.hex
        await bundle_storage.materialise_dir(row.manifest_digest, destination)
        assert (destination / "SKILL.md").is_file()
    assert list((services.settings.bundle_root / "skill2env-intake").iterdir()) == []


@pytest.mark.parametrize("route", ["github", "skillhub"])
@pytest.mark.parametrize("backend", ["docker", "gcpbatch"])
async def test_configured_remote_source_routes_persist_private_pinned_snapshots(
    client,
    api_app,
    users,
    session,
    bundle_storage,
    tmp_path,
    monkeypatch,
    route,
    backend,
):
    """Hermetic remote previews persist real CAS snapshots through enabled routes."""
    configure = _configure_gcp if backend == "gcpbatch" else _configure
    services = configure(api_app, tmp_path)
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    revision, path = "a" * 40, "folder/demo"
    url = f"https://github.com/demo/skills/tree/{revision}/{path}"
    calls = []

    async def preview(storage, *args, before_store):
        """Replace only the remote downloader while storing a real immutable bundle."""
        assert storage is bundle_storage
        calls.append(args)
        snapshots = await sources.preview_upload(
            storage, _zip({"demo/SKILL.md": "---\nname: demo\n---\nDo the work.\n"})
        )
        selected = [
            snapshot.model_copy(
                update={
                    "source_kind": route,
                    "source_url": url,
                    "source_revision": revision,
                    "skill_path": path,
                }
            )
            for snapshot in snapshots
        ]
        await before_store(selected)
        return selected

    monkeypatch.setattr(sources, f"preview_{route}", preview)
    body = {"url": url, "skill_path": path} if route == "github" else {"path": path}
    response = await client.post(
        f"/skill2env/sources/{route}", headers=as_user("dev-contributor"), json=body
    )
    assert response.status_code == 200, response.text
    assert calls == ([(url, path)] if route == "github" else [(path,)])
    [item] = response.json()["items"]
    [row] = list(await session.scalars(sa.select(Skill2EnvSource)))
    assert item["source_id"] == str(row.source_id)
    assert item["source_kind"] == row.snapshot["source_kind"] == route
    assert item["source_revision"] == row.snapshot["source_revision"] == revision
    assert item["skill_path"] == row.snapshot["skill_path"] == path
    assert item["source_url"] == row.snapshot["source_url"] == url
    assert row.owner_id == "dev-contributor"
    assert "owner_id" not in item and "storage_url" not in item
    assert item["manifest_digest"] == row.manifest_digest
    destination = tmp_path / "remote-snapshot"
    await bundle_storage.materialise_dir(row.manifest_digest, destination)
    assert (
        destination / "SKILL.md"
    ).read_text() == "---\nname: demo\n---\nDo the work.\n"


@pytest.mark.parametrize("invalid", ["not_zip", "no_skill", "compressed_limit"])
async def test_invalid_local_zip_never_persists_sources_or_cas(
    client, api_app, users, session, bundle_storage, tmp_path, monkeypatch, invalid
):
    """Malformed, skill-less, and above-32-MiB ZIPs persist no source bytes or rows."""
    services = _configure(api_app, tmp_path)
    monkeypatch.setattr(sources, "get_settings", lambda: services.settings)
    cas = AsyncMock(wraps=bundle_storage.put_dir_layered)
    rows = AsyncMock(wraps=skill2env.store_sources)
    monkeypatch.setattr(bundle_storage, "put_dir_layered", cas)
    monkeypatch.setattr(skill2env, "store_sources", rows)
    payload = (
        b"not ZIP"
        if invalid == "not_zip"
        else _zip({"README.md": "No skill here."})
        if invalid == "no_skill"
        else b"x" * (32 * 1024**2 + 1)
    )
    response = await client.post(
        "/skill2env/sources/upload",
        content=payload,
        headers={**as_user("dev-contributor"), "Content-Type": "application/zip"},
    )
    assert response.status_code == (413 if invalid == "compressed_limit" else 422)
    cas.assert_not_awaited()
    rows.assert_not_awaited()
    assert (
        await session.scalar(sa.select(sa.func.count()).select_from(Skill2EnvSource))
        == 0
    )
    assert list((services.settings.bundle_root / "skill2env-intake").iterdir()) == []
