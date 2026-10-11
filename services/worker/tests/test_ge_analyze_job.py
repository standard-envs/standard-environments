"""A `ge_analyze` job: the worker mints the submitter's key into the agent's secret
channel just before launch, and the job's end revokes it."""

from __future__ import annotations

from dataclasses import replace

import sqlalchemy as sa
from harbor_fixtures import job_result
from test_job_submission import CONTRIBUTOR, FakeRunner, make_service

from ge_api.db.tables import Analysis, JobSubmission, SkillOverlay
from ge_api.db.tables.identity import ApiKey
from ge_api.services.analyses import target_spec
from ge_api.services.analysis_launch import (
    KEY_ENV,
    LAUNCH_ENV,
    URL_ENV,
    launch_analysis,
    register_analysis_plugin,
)
from ge_api.services.credentials import register_credential
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.runner import RunStatus
from ge_worker.testing import drive

ORIGIN = "https://ge.test"


async def test_the_job_runs_with_its_own_key_and_loses_it_when_it_ends(
    session, users, bundle_storage, tmp_path, monkeypatch
) -> None:
    """The spec's agent secrets hold the key, URL and analysis id and the stored config
    holds none; a job ending unpublished fails its analysis and revokes its key."""

    async def admit(session, **_):  # noqa: ANN001, ANN202
        """The credential's catalog, admitting the model."""
        return {}

    async def sandbox(selection, **_):  # noqa: ANN001, ANN202
        """The docker lane's admission, whose published base images this test lacks."""
        return selection.provider, {}

    # The credential's live model catalog and the lane's image admission belong to the
    # API's jobs and sandbox suites.
    monkeypatch.setattr(
        "ge_api.services.analysis_launch.validate_models_for_selected_credential", admit
    )
    monkeypatch.setattr("ge_api.services.analysis_launch.resolve_sandbox", sandbox)
    folder = tmp_path / "overlay" / "analyze-runs"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: analyze-runs\n---\n# Analyze runs\n")
    stored = await bundle_storage.put_dir_layered(tmp_path / "overlay")
    overlay = SkillOverlay(
        owner_id="dev-admin",
        manifest_digest=stored.digest,
        folders=["analyze-runs"],
        file_count=1,
        unpacked_bytes=40,
    )
    session.add(overlay)
    await session.flush()
    await register_analysis_plugin(
        session,
        overlay_id=overlay.overlay_id,
        folder="analyze-runs",
        version="0.3.0",
        agents=["claude-code"],
    )
    source = JobSubmission(
        harbor_job_config={},
        submitted_by=CONTRIBUTOR.user_id,
        status=RunStatus.SUCCEEDED,
    )
    session.add(source)
    runner = FakeRunner(job_result([]))
    service = make_service(
        session, runner, data_dir=tmp_path / "data", storage=bundle_storage
    )
    settings = service._services.settings.model_copy(update={"web_origin": ORIGIN})
    service._services = replace(service._services, settings=settings)
    credential = await register_credential(
        session,
        service._services.secrets,
        user_id=CONTRIBUTOR.user_id,
        provider=CredentialProvider.ANTHROPIC,
        kind=CredentialKind.API_KEY,
        label="analysis",
        secret="sk-ant-api03-" + "A9x_Kd3Qw8Ex2m" * 3,
        salt="ge-analyze-test",
    )
    await session.flush()
    analysis = await launch_analysis(
        session,
        bundle_storage,
        settings,
        target_spec(round_id=None, group_id=None, job_ids=[source.job_id]),
        CONTRIBUTOR,
        agent="claude-code",
        model="claude-sonnet-5-5",
        credential_id=credential.credential_id,
        environment="docker",
        catalogs=None,
    )
    analysis_id, job_id = analysis.analysis_id, analysis.job_id
    await session.commit()

    await drive(service)

    assert len(runner.submissions) == 1
    secrets = runner.submissions[0].agent_secret_env
    assert set(secrets) == {KEY_ENV, URL_ENV, LAUNCH_ENV}
    assert (secrets[URL_ENV], secrets[LAUNCH_ENV]) == (
        f"{ORIGIN}/api/ge",
        str(analysis_id),
    )
    job = await session.get(JobSubmission, job_id, populate_existing=True)
    assert job is not None and secrets[KEY_ENV] not in str(job.harbor_job_config)
    key = await session.scalar(
        sa.select(ApiKey).where(ApiKey.label == f"ge-analyze {analysis_id}")
    )
    assert key is not None and key.revoked_at is not None
    row = await session.get(Analysis, analysis_id, populate_existing=True)
    assert row is not None and row.status == "failed" and row.key_prefix is None
