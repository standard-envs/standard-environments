import pytest
from test_aws_sandbox_preflight import configured
from test_on_demand_images import ingest_source_task, source_settings

from ge_api.schemas import SandboxSelection
from ge_api.services.jobs import JobSubmissionRefused
from ge_api.services.sandbox import resolve_run_group_sandboxes, resolve_sandbox
from ge_core.models.review import ReviewState


@pytest.mark.parametrize("group", [False, True])
async def test_source_admission_requires_configured_trusted_egress(
    session, users, bundle_storage, tmp_path, monkeypatch, group
):
    task = await ingest_source_task(session, bundle_storage, tmp_path / "task")
    task.state = ReviewState.ACCEPTED
    settings = source_settings()
    settings.gcpbatch.egress_sidecar_image = None
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *args, **kwargs: []
    )
    options = dict(
        settings=settings,
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
    )
    with pytest.raises(JobSubmissionRefused, match="configured trusted egress"):
        if group:
            await resolve_run_group_sandboxes(
                SandboxSelection(provider="gcpbatch"), tasks=[task], **options
            )
        else:
            await resolve_sandbox(
                SandboxSelection(provider="gcpbatch"), task=task, **options
            )


@pytest.mark.parametrize("provider", ["gcpbatch", "awsbatch"])
@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("invalid", ["missing", "unknown", "private_ip"])
async def test_build_network_policy_fails_closed_at_every_admission_route(
    session, users, bundle_storage, tmp_path, monkeypatch, provider, group, invalid
):
    root = tmp_path / "task"
    task = await ingest_source_task(session, bundle_storage, root)
    task.state = ReviewState.ACCEPTED
    toml = root / "task.toml"
    text = toml.read_text()
    if invalid == "missing":
        before, policy = text.split("[metadata.ge.build_network]", 1)
        text = (
            before
            + "[metadata.ge.source_images]"
            + policy.split("[metadata.ge.source_images]", 1)[1]
        )
    elif invalid == "unknown":
        text = text.replace('mode="allowlist"', 'mode="unrestricted"')
    else:
        text = text.replace(
            'allowed_hosts=["registry.example"]', 'allowed_hosts=["169.254.169.254"]'
        )
    toml.write_text(text)
    task.archive_digest = (await bundle_storage.put_dir_layered(root)).digest
    monkeypatch.setattr(
        "ge_api.services.sandbox.preflight_reasons", lambda *args, **kwargs: []
    )
    options = dict(
        settings=configured() if provider == "awsbatch" else source_settings(),
        storage=bundle_storage,
        session=session,
        bundle_root=tmp_path / "materialized",
    )
    with pytest.raises(JobSubmissionRefused, match="build_network"):
        if group:
            await resolve_run_group_sandboxes(
                SandboxSelection(provider=provider), tasks=[task], **options
            )
        else:
            await resolve_sandbox(
                SandboxSelection(provider=provider), task=task, **options
            )
