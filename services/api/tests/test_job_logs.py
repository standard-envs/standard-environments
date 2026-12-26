"""Job diagnostics remain readable without creating synthetic trials."""

import asyncio
import gc
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.deps import get_current_user, get_services, get_session
from ge_api.routers.jobs import router
from ge_api.services.job_logs import MAX_LOG_BYTES, local_log, retained_log
from ge_cli_core.scrubber import scrub
from ge_core.adapters.local_storage import LocalFileStorage
from ge_core.layer_manifest import LayerEntry, encode_layer_manifest
from ge_core.models.credential import CredentialKind


@pytest.fixture(autouse=True)
def no_redaction_materials(monkeypatch):
    """No captured redaction materials for each test."""
    from ge_api.services import job_logs

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        job_logs, "read_job_log_redaction_materials", AsyncMock(return_value=[])
    )


def _empty_execute() -> AsyncMock:
    """Return an AsyncSession.execute stub yielding zero plugin gateway rows."""
    return AsyncMock(return_value=SimpleNamespace(all=lambda: []))


def _assert_plugin_route_query(stmt, job_id) -> None:
    """Verify the plugin-route query filters by *job_id* without a role filter."""
    compiled = stmt.compile()
    sql = str(compiled)
    assert "WHERE " in sql, sql
    where_clause = sql.split("WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
    assert "plugin_run_gateway_routes.run_id =" in where_clause, where_clause
    assert job_id in compiled.params.values()
    assert "role" not in where_clause.lower(), where_clause


@pytest.mark.anyio
async def test_retained_pretrial_log_is_bounded_and_scrubbed(tmp_path):
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    secret = "sk-ant-api03-" + "aB3dE5fG7h" * 10
    (output / "harbor.log").write_text("AGY_MODEL_EFFORT is missing " + secret)
    (output / "job.yaml").write_text("private configuration")
    stored = await storage.put_dir_layered(output)
    log = await retained_log(storage, stored.digest, "agent")
    assert log.status == "available"
    assert "AGY_MODEL_EFFORT is missing" in log.content
    assert secret not in log.content
    assert not log.truncated
    (output / "harbor.log").write_text("x" * (MAX_LOG_BYTES + 50))
    stored = await storage.put_dir_layered(output)
    log = await retained_log(storage, stored.digest, "agent")
    assert log.truncated
    assert len(log.content) == MAX_LOG_BYTES


@pytest.mark.anyio
async def test_a_log_manifest_over_16_mib_is_read(tmp_path):
    """The log read sets no manifest limit of its own, only the shared reader's."""
    storage = LocalFileStorage(tmp_path / "cas")
    stored_log = await storage.put_bytes(b"AGY_MODEL_EFFORT is missing")
    manifest = encode_layer_manifest(
        [
            LayerEntry(path=name, digest=stored_log.digest, size=stored_log.size_bytes)
            for name in ("harbor.log", "a" * (16 * 1024 * 1024))
        ]
    )
    stored = await storage.put_bytes(manifest)
    log = await retained_log(storage, stored.digest, "agent")
    assert log.status == "available"
    assert "AGY_MODEL_EFFORT is missing" in log.content


@pytest.mark.anyio
async def test_manifest_digest_mismatch_is_refused():
    storage = SimpleNamespace(get_prefix=AsyncMock(return_value=b"{}"))
    with pytest.raises(ValueError, match="invalid output manifest"):
        await retained_log(storage, "sha256:" + "0" * 64, "agent")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "admin,owner,status", [(False, False, 404), (False, True, 200), (True, False, 200)]
)
@pytest.mark.usefixtures("unpinned")
async def test_log_route_owner_or_admin_without_trials(tmp_path, admin, owner, status):
    """Retained job logs admit owners and admins without requiring ingested trials."""
    job_id = uuid4()
    root = tmp_path / "run"
    (root / "jobs" / str(job_id)).mkdir(parents=True)
    (root / "harbor.log").write_text("AGY_MODEL_EFFORT is missing")
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=None,
        harbor_job_config={},
        status="failed",
        log_redaction_by_pattern=False,
        credential_for=lambda role: None,
        environment="docker",
        output_dir=str(root / "jobs" / str(job_id)),
    )
    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(return_value=job),
        scalars=AsyncMock(return_value=[]),
        scalar=AsyncMock(return_value=False),
        execute=_empty_execute(),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner" if owner else "other", is_admin=admin
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=None, secrets=None, storage=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")
        if status == 200:
            again = await client.get(f"/jobs/{job_id}/logs")
            assert again.status_code == 200
            assert again.json() == response.json()
    assert response.status_code == status
    if status == 200:
        assert response.json()[0]["content"] == "AGY_MODEL_EFFORT is missing"
    else:
        session.scalars.assert_not_called()


@pytest.mark.parametrize("snapshot", [False, True])
def test_local_log_refuses_symlinks(tmp_path, snapshot):
    job_id = uuid4()
    root = tmp_path / "run"
    (root / "jobs" / str(job_id)).mkdir(parents=True)
    secret = tmp_path / "secret"
    secret.write_text("secret")
    output = root / "snapshot" if snapshot else root / "jobs" / str(job_id)
    output.mkdir(parents=True, exist_ok=True)
    (output if snapshot else root).joinpath("harbor.log").symlink_to(secret)
    with pytest.raises(ValueError):
        local_log(SimpleNamespace(job_id=job_id, output_dir=str(output)))


@pytest.mark.parametrize("snapshot", [False, True])
def test_local_log_supports_runner_and_snapshot_layouts(tmp_path, snapshot):
    job_id = uuid4()
    output = tmp_path / "snapshot" if snapshot else tmp_path / "jobs" / str(job_id)
    output.mkdir(parents=True)
    log_root = output if snapshot else tmp_path
    (log_root / "harbor.log").write_text("retained local failure")
    log = local_log(SimpleNamespace(job_id=job_id, output_dir=str(output)))
    assert log.status == "available"
    assert log.content == "retained local failure"


@pytest.mark.anyio
async def test_scrub_before_tail_retains_final_error_without_partial_pem(tmp_path):
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    pem = "-----BEGIN PRIVATE KEY-----\n" + "PRIVATEKEYDATA" * 20
    payload = (
        "x" * (MAX_LOG_BYTES - 100) + pem + "\n-----END PRIVATE KEY-----\nfinal failure"
    )
    (output / "harbor.log").write_text(payload)
    stored = await storage.put_dir_layered(output)
    remote = await retained_log(storage, stored.digest, "agent")
    local = local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(output)))
    for log in (remote, local):
        assert log.content.endswith("final failure")
        assert "PRIVATEKEYDATA" not in log.content
        assert len(log.content.encode()) <= MAX_LOG_BYTES


@pytest.mark.anyio
async def test_source_limit_is_explicit_for_local_and_remote(tmp_path, monkeypatch):
    from ge_api.services import job_logs

    monkeypatch.setattr(job_logs, "MAX_SOURCE_BYTES", 100)
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("x" * 101)
    stored = await storage.put_dir_layered(output)
    assert (await retained_log(storage, stored.digest, "agent")).status == "too_large"
    assert (
        local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(output))).status
        == "too_large"
    )


@pytest.mark.anyio
@pytest.mark.parametrize("partial_rows", [False, True])
async def test_running_handle_exposes_retained_phase_before_metadata_rows(
    tmp_path, monkeypatch, partial_rows
):
    """Running handle exposes retained phase before metadata rows."""
    import json

    from ge_api.services import job_logs

    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("agent completed; grader pending")
    stored = await storage.put_dir_layered(output)
    factory = AsyncMock(
        return_value=SimpleNamespace(
            get_prefix=storage.get_prefix,
            open_reader=storage.open_reader,
            close=AsyncMock(),
        )
    )
    monkeypatch.setattr(job_logs, "phase_storage", factory)
    job = SimpleNamespace(
        job_id=uuid4(),
        environment="gcpbatch",
        external_ref=json.dumps(
            {
                "agent": {"output_digest": stored.digest},
                "grader": {"output_digest": None},
            }
        ),
    )
    phases = (
        [SimpleNamespace(phase="agent", output_digest=None)] if partial_rows else []
    )
    logs = await job_logs.read_job_logs(job, phases, None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [
        ("agent", "available"),
        ("grader", "missing"),
    ]
    assert logs[0].content == "agent completed; grader pending"


@pytest.mark.anyio
async def test_gcp_log_client_uses_the_impersonated_worker(monkeypatch):
    """OQ4: the log reader acts as ge-batch-worker by impersonation; no key is read."""
    import json
    from unittest.mock import Mock

    from ge_api.services.job_logs import phase_storage

    credentials = Mock()
    impersonate = Mock(return_value=credentials)
    monkeypatch.setattr("ge_core.gcp_batch.credentials.worker_credentials", impersonate)
    client = Mock()
    constructor = Mock(return_value=client)
    monkeypatch.setattr("google.cloud.storage.Client", constructor)
    settings = _u9_settings()
    settings.gcpbatch.bucket = "logs"
    job = SimpleNamespace(
        environment="gcpbatch",
        external_ref=json.dumps({"project": "project", "bucket": "logs"}),
    )
    storage = await phase_storage(settings, job, "agent")
    await storage.close()
    impersonate.assert_called_once_with(
        "ge-batch-worker@project.iam.gserviceaccount.com"
    )
    constructor.assert_called_once_with(project="project", credentials=credentials)


@pytest.mark.anyio
async def test_oversized_log_keeps_final_failure_in_both_lanes(tmp_path):
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("old output " * MAX_LOG_BYTES + "FINAL FAILURE")
    stored = await storage.put_dir_layered(output)
    for log in (
        await retained_log(storage, stored.digest, "agent"),
        local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(output))),
    ):
        assert log.truncated
        assert log.content.endswith("FINAL FAILURE")
        assert len(log.content.encode()) <= MAX_LOG_BYTES


@pytest.mark.anyio
@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("subscription", [False, True])
async def test_log_route_masks_opaque_owner_credentials_or_refuses(
    tmp_path, admin, available, subscription
):
    import json

    from ge_api.db.tables import JobSubmission, UserCredential
    from ge_core.models.credential import CredentialRole
    from ge_core.ports.secrets import SecretNotFound

    job_id, credential_id = uuid4(), uuid4()
    opaque = "vendoropaque-7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    token_json = json.dumps(
        {"tokens": {"access_token": opaque, "refresh_token": "rt-old"}}
    )
    output = tmp_path / "snapshot"
    output.mkdir()
    (output / "harbor.log").write_text(
        "failed with " + opaque + ' {"refresh_token":"rt-old"}'
    )
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="owner",
        secret_ref="bound",
        kind=CredentialKind.API_KEY,
        revoked_at=None,
    )
    job = SimpleNamespace(
        job_id=job_id,
        log_redaction_by_pattern=False,
        submitted_by="owner",
        gateway_route=None,
        harbor_job_config={},
        status="failed",
        environment="docker",
        output_dir=str(output),
        credential_for=lambda role: (
            credential_id if role == CredentialRole.JUDGE else None
        ),
    )
    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(
            side_effect=lambda model, key: job if model is JobSubmission else credential
        ),
        scalar=AsyncMock(return_value="bound"),
        scalars=AsyncMock(side_effect=[[], [credential]]),
        execute=_empty_execute(),
    )
    store = SimpleNamespace(
        get=AsyncMock(return_value=token_json if subscription else opaque)
    )
    if not available:
        store.get.side_effect = SecretNotFound("bound")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="admin" if admin else "owner", is_admin=admin
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=None, secrets=store, storage=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")
    assert response.status_code == 200
    assert "rt-old" not in response.text
    assert response.json()[0]["status"] == "available"
    assert "failed with" in response.json()[0]["content"]
    if available:
        assert opaque not in response.text
    session.get.assert_any_await(UserCredential, credential_id)


@pytest.mark.anyio
async def test_remote_log_uses_registered_opaque_scrubber(tmp_path):
    from ge_cli_core.scrubber import Scrubber

    opaque = "vendoropaque-7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("remote failure: " + opaque)
    stored = await storage.put_dir_layered(output)
    log = await retained_log(storage, stored.digest, "agent", Scrubber([opaque]))
    assert log.status == "available"
    assert "remote failure:" in log.content
    assert opaque not in log.content


def _log_app(monkeypatch, read) -> FastAPI:
    """The log route for one owner's job, with *read* in place of the log reader."""
    from ge_api.routers import jobs

    job = SimpleNamespace(submitted_by="owner", source_agent_job_id=None)
    monkeypatch.setattr(jobs, "_readable_job", AsyncMock(return_value=job))
    monkeypatch.setattr(
        jobs, "credential_scrubber", AsyncMock(return_value=(scrub, "fingerprint"))
    )
    monkeypatch.setattr(jobs, "read_job_logs", read)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner", is_admin=False
    )
    app.dependency_overrides[get_session] = lambda: SimpleNamespace(
        scalars=AsyncMock(return_value=[]), close=AsyncMock()
    )
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=None, secrets=None, storage=None
    )
    return app


@pytest.mark.anyio
async def test_a_moving_log_can_be_read_again_at_once_and_by_several_people(
    monkeypatch,
):
    """START-SH-LIVELOG: a running log moves every second, so no read is refused for
    coming soon after, or beside, another."""
    import asyncio

    entered, release = [], asyncio.Event()

    async def read(*_args, **_kwargs):
        """Hold every read open until three run together."""
        entered.append(None)
        if len(entered) == 3:
            release.set()
        await asyncio.wait_for(release.wait(), 0.5)
        return []

    app = _log_app(monkeypatch, read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        url = f"/jobs/{uuid4()}/logs"
        together = await asyncio.gather(*(client.get(url) for _ in range(3)))
        after = await client.get(url)
    assert [r.status_code for r in (*together, after)] == [200] * 4


@pytest.mark.anyio
async def test_a_log_read_holds_no_database_connection(monkeypatch):
    """START-SH-LIVELOG: a bucket read can take a second, so many open logs would
    leave other requests no connection if each kept its own."""
    from ge_api.routers import jobs

    session = SimpleNamespace(
        scalars=AsyncMock(return_value=[]), close=AsyncMock(return_value=None)
    )
    closed_at_read = []

    async def read(*_args, **_kwargs):
        """Note whether the session was closed when the read began."""
        closed_at_read.append(session.close.await_count)
        return []

    _log_app(monkeypatch, read)
    services = SimpleNamespace(settings=None, secrets=None, storage=None)
    await jobs.get_job_logs(
        SimpleNamespace(user_id="owner"), session, services, uuid4()
    )
    assert closed_at_read == [1]


@pytest.mark.anyio
async def test_a_cancelled_log_request_lets_its_read_finish(monkeypatch):
    """The read owns a storage client and a thread, so leaving the page must not end
    it halfway."""
    import asyncio

    from ge_api.routers import jobs

    entered, release, finished = asyncio.Event(), asyncio.Event(), []

    async def read(*_args, **_kwargs):
        """Read until released, then record the end."""
        entered.set()
        await asyncio.wait_for(release.wait(), 0.5)
        finished.append(True)
        return []

    _log_app(monkeypatch, read)
    services = SimpleNamespace(settings=None, secrets=None, storage=None)
    session = SimpleNamespace(scalars=AsyncMock(return_value=[]), close=AsyncMock())
    request = asyncio.create_task(
        jobs.get_job_logs(SimpleNamespace(user_id="owner"), session, services, uuid4())
    )
    await asyncio.wait_for(entered.wait(), 0.5)
    request.cancel()
    await asyncio.sleep(0)
    assert not request.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(request, 0.5)
    assert finished == [True]


@pytest.mark.anyio
async def test_each_remote_log_read_goes_to_storage_and_masks_with_its_scrubber(
    tmp_path, monkeypatch
):
    """SN-U8: no log cache. Two identical reads read storage twice (a per-process
    cache made replicas disagree), and each is masked by the scrubber it is given."""
    import json

    from ge_api.services import job_logs
    from ge_cli_core.scrubber import Scrubber

    source = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    opaque = "vendoropaque-7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    (output / "harbor.log").write_text(opaque)
    stored = await source.put_dir_layered(output)
    factory = AsyncMock(
        return_value=SimpleNamespace(
            get_prefix=source.get_prefix,
            open_reader=source.open_reader,
            close=AsyncMock(),
        )
    )
    monkeypatch.setattr(job_logs, "phase_storage", factory)
    settings = SimpleNamespace(
        gcpbatch=SimpleNamespace(model_dump_json=lambda: "estate-a")
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        environment="gcpbatch",
        external_ref=json.dumps({"agent": {"output_digest": stored.digest}}),
    )

    async def read(masker):
        """The job's logs scrubbed by *masker*."""
        return await job_logs.read_job_logs(job, [], settings, None, masker)

    first = await read(scrub)
    second = await read(scrub)
    assert first == second
    assert factory.await_count == 2
    masked = await read(Scrubber([opaque]))
    assert opaque not in masked[0].content
    assert factory.await_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("admin", [False, True])
async def test_rotated_subscription_logs_still_serve_masked_by_live_keys_and_shapes(
    tmp_path, monkeypatch, admin
):
    """STA-115 Ruling 3: subscription logs stay readable, masked by live keys/shapes."""
    from ge_api.db.tables import JobSubmission

    job_id, credential_id = uuid4(), uuid4()
    new_token = "newopaque-7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    (tmp_path / "harbor.log").write_text(f"ran ok {new_token}")
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="owner",
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret_ref="rotated-B",
        revoked_at=None,
    )
    job = SimpleNamespace(
        job_id=job_id,
        log_redaction_by_pattern=False,
        submitted_by="owner",
        gateway_route=None,
        harbor_job_config={},
        status="failed",
        environment="docker",
        output_dir=str(tmp_path),
        credential_for=lambda role: credential_id,
    )
    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(
            side_effect=lambda model, key: job if model is JobSubmission else credential
        ),
        scalars=AsyncMock(return_value=[]),
        execute=_empty_execute(),
    )
    store = SimpleNamespace(get=AsyncMock(return_value=new_token))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="admin" if admin else "owner", is_admin=admin
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=None, secrets=store, storage=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")
    assert response.status_code == 200
    assert response.json()[0]["status"] == "available"
    assert "ran ok" in response.json()[0]["content"]
    assert new_token not in response.text


@pytest.mark.anyio
async def test_a_pattern_scrubbed_run_serves_its_log_without_a_key_copy(
    tmp_path, monkeypatch
):
    """A run launched after 2026-09-29 keeps no key copy; its log is scrubbed by
    the vault's current material and patterns, never withheld for the missing copy."""
    import json

    from ge_api.db.tables import JobSubmission
    from ge_core.ports.secrets import SecretNotFound

    job_id, credential_id = uuid4(), uuid4()
    current_token = "currentOpaque-7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    blob = json.dumps({"tokens": {"access_token": current_token}})
    (tmp_path / "harbor.log").write_text(f"agent diagnostic x{current_token}\n")
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="owner",
        kind=CredentialKind.OAUTH_SUBSCRIPTION,
        secret_ref="oauth-B",
        revoked_at=None,
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        # Released at finish: `LiteLlmRouteLifecycle.release` deletes its key.
        gateway_route=SimpleNamespace(job_id=job_id, secret_ref="released-key"),
        status="failed",
        environment="docker",
        output_dir=str(tmp_path),
        log_redaction_by_pattern=True,
        credential_for=lambda role: credential_id,
    )
    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(
            side_effect=lambda model, key: job if model is JobSubmission else credential
        ),
        scalars=AsyncMock(return_value=[]),
        execute=_empty_execute(),
    )

    async def vault(ref):
        if ref == "oauth-B":
            return blob
        raise SecretNotFound(ref)

    store = SimpleNamespace(get=AsyncMock(side_effect=vault))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner", is_admin=False
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=None, secrets=store, storage=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")

    assert response.status_code == 200
    assert response.json()[0]["status"] == "available"
    assert "agent diagnostic" in response.json()[0]["content"]
    assert current_token not in response.text


@pytest.mark.anyio
async def test_a_pattern_scrubbed_run_keeps_reading_once_its_key_is_revoked(
    monkeypatch,
):
    """STA-115 Ruling 3: revoked key never withholds a run; live keys/shapes mask."""
    from ge_api.services import job_logs
    from ge_core.ports.secrets import SecretNotFound

    job_id, credential_id = uuid4(), uuid4()
    live_secret = "LiveOpaqueSecret1234567890abcdef"
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="owner",
        kind=CredentialKind.API_KEY,
        secret_ref="revoked-ref",
        revoked_at=datetime(2026, 9, 30, tzinfo=UTC),
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: credential_id,
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=credential), execute=_empty_execute()
    )
    from ge_api.services import credentials

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        credentials,
        "list_credentials",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    credential_id=uuid4(),
                    user_id="owner",
                    secret_ref="live-ref",
                    revoked_at=None,
                )
            ]
        ),
    )

    async def vault(ref):
        """Simulate the deleted blob of a revoked key and return the live secret."""
        if ref == "live-ref":
            return live_secret
        raise SecretNotFound(ref)

    store = SimpleNamespace(get=AsyncMock(side_effect=vault))
    scrubber, _fingerprint = await job_logs.credential_scrubber(session, store, job)
    masked = scrubber(f"ok {live_secret} sk-ant-api03-1234567890abcdef1234567890abcdef")
    assert "ok" in masked
    assert live_secret not in masked
    assert "sk-ant-api03-" not in masked


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("revoked", "holder", "by_pattern", "vault_error", "capture", "outage"),
    [
        pytest.param(True, "owner", True, "missing", None, False, id="revoked-key"),
        pytest.param(False, "another", True, None, None, False, id="binding-gone"),
        pytest.param(False, "owner", False, "missing", None, False, id="blob-gone"),
        pytest.param(False, "owner", True, "outage", None, True, id="vault-outage"),
        pytest.param(
            False, "owner", True, "missing", "missing", False, id="capture-gone"
        ),
        pytest.param(False, "owner", True, None, "outage", True, id="capture-outage"),
    ],
)
async def test_only_a_vault_or_capture_outage_stops_building_a_run_scrubber(
    monkeypatch, revoked, holder, by_pattern, vault_error, capture, outage
):
    """STA-115 Ruling 3: revoked/missing keys build a scrubber; only outages None."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import job_log_redaction, job_logs
    from ge_core.ports.secrets import SecretNotFound

    captures = {
        None: None,
        "missing": job_log_redaction.JobLogRedactionMissing("gone"),
        "outage": job_log_redaction.JobLogRedactionUnavailable("unreadable"),
    }

    job_id, credential_id = uuid4(), uuid4()
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id=holder,
        kind=CredentialKind.API_KEY,
        secret_ref="bound-ref",
        revoked_at=datetime(2026, 9, 30, tzinfo=UTC) if revoked else None,
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=None,
        source_agent_job_id=None,
        log_redaction_by_pattern=by_pattern,
        credential_for=lambda role: credential_id,
    )

    async def get(model, key, **_options):
        """The run for its own id, the bound credential for any other."""
        return job if model is JobSubmission else credential

    async def vault(ref):
        """Fail as a lost blob or an unreachable vault does."""
        raise SecretNotFound(ref) if vault_error == "missing" else OSError("down")

    session = SimpleNamespace(
        get=get, scalar=AsyncMock(return_value="bound-ref"), execute=_empty_execute()
    )
    store = SimpleNamespace(get=vault)
    from ge_api.services import credentials

    monkeypatch.setattr(
        job_logs,
        "load_job_log_redaction_refs",
        AsyncMock(return_value=None if capture is None else ["cap-ref"]),
    )
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        AsyncMock(return_value=[], side_effect=captures[capture]),
    )
    monkeypatch.setattr(credentials, "list_credentials", AsyncMock(return_value=[]))

    built = await job_logs.build_run_scrubber(session, store, job_id)
    ran = await job_logs.run_scrubber(session, store, job_id)
    if outage:
        assert built is None and ran is None
    else:
        assert built is not None and ran is not None


@pytest.mark.anyio
async def test_a_mismatched_gateway_route_still_masks_its_secret(monkeypatch):
    """STA-154: a route row bound to another job still masks its own key."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import job_logs

    secret = "OpaqueRoute7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    capture = "OpaqueCapture7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=SimpleNamespace(job_id=uuid4(), secret_ref="route-ref"),
        log_redaction_by_pattern=False,
        credential_for=lambda role: None,
    )

    async def get(model, key, **_options):
        """Return the job for its id, else nothing."""
        return job if model is JobSubmission else None

    async def vault(ref):
        """Return the route's stored secret."""
        return secret

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=["cap-ref"])
    )
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        AsyncMock(return_value=[capture]),
    )
    scrubber, _ = await job_logs.credential_scrubber(
        SimpleNamespace(get=get, execute=_empty_execute()),
        SimpleNamespace(get=vault),
        job,
    )
    masked = scrubber(f"capture {capture} route {secret}")
    assert capture not in masked
    assert secret not in masked


@pytest.mark.anyio
async def test_a_scrubber_build_logs_its_time_and_every_vault_read_it_made(monkeypatch):
    """`scrubber_secrets` counts each vault read the build made, through the capture,
    gateway and submitter-key helpers alike, and the values it read are still masked."""
    from ge_api import performance
    from ge_api.services import job_logs

    secrets = {
        ref: f"Opaque{ref.title()}7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
        for ref in ("capture", "route", "first", "second")
    }
    job_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=SimpleNamespace(job_id=job_id, secret_ref="route"),
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
    )

    from ge_api.services import credentials

    async def read_captured(store, refs):
        """Read the one recorded capture through the store, as production does."""
        return [await store.get(refs[0])]

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=["capture"])
    )
    monkeypatch.setattr(job_logs, "read_job_log_redaction_materials", read_captured)
    monkeypatch.setattr(
        credentials,
        "list_credentials",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    credential_id=uuid4(),
                    user_id="owner",
                    secret_ref=ref,
                    revoked_at=None,
                )
                for ref in ("first", "second")
            ]
        ),
    )
    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: secrets[ref]))
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        scrubber, _ = await job_logs.credential_scrubber(
            SimpleNamespace(get=AsyncMock(), execute=_empty_execute()), store, job
        )
    finally:
        performance._timings.reset(token)
    assert timings.scrubber_secrets == store.get.await_count == 4
    assert timings.scrubber_ms > 0
    masked = scrubber(" ".join(secrets.values()))
    assert not any(secret in masked for secret in secrets.values())


@pytest.mark.anyio
async def test_a_missing_regrade_source_job_falls_back_to_submitter_keys(monkeypatch):
    """STA-154: a missing source agent run still masks the submitter's revoked key."""
    from ge_api.db.tables import JobSubmission, Trial
    from ge_api.services import job_logs

    source_secret = "OpaqueSource7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    grader_secret = "OpaqueGrader7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    capture_secret = "OpaqueCapture7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    source_id, trial_id = uuid4(), uuid4()
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="grader",
        gateway_route=None,
        log_redaction_by_pattern=False,
        source_agent_job_id=source_id,
        retry_of_trial_id=trial_id,
        credential_for=lambda role: None,
    )
    trial = SimpleNamespace(submitted_by="source-owner")

    async def get(model, key, **_options):
        """Return the regrade job or its surviving trial, else nothing."""
        if model is JobSubmission and key == job.job_id:
            return job
        if model is Trial and key == trial_id:
            return trial
        return None

    from ge_api.services import credentials

    async def list_owner(_session, *, user_id, include_revoked):
        """Return each owner's revoked key reference."""
        assert include_revoked is True
        return [
            SimpleNamespace(
                credential_id=uuid4(),
                user_id=user_id,
                secret_ref=f"ref:{user_id}",
                revoked_at=None,
            )
        ]

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=["cap-ref"])
    )
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        AsyncMock(return_value=[capture_secret]),
    )
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(side_effect=list_owner)
    )
    built = await job_logs.build_run_scrubber_with_fingerprint(
        SimpleNamespace(get=get, execute=_empty_execute()),
        SimpleNamespace(
            get=AsyncMock(
                side_effect=lambda ref: {
                    "ref:source-owner": source_secret,
                    "ref:grader": grader_secret,
                }[ref]
            )
        ),
        job.job_id,
    )
    assert built is not None
    masked = built[0](
        f"capture {capture_secret} source {source_secret} grader {grader_secret}"
    )
    assert capture_secret not in masked
    assert source_secret not in masked
    assert grader_secret not in masked


@pytest.mark.anyio
async def test_job_logs_route_masks_a_regrade_source_credential(tmp_path, monkeypatch):
    """STA-154: /jobs/{id}/logs joins a regrade's source run, not just its own keys."""
    from ge_api.db.tables import JobSubmission

    source_secret = "OpaqueSource7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    source_id, job_id = uuid4(), uuid4()
    (tmp_path / "harbor.log").write_text(f"source output {source_secret}")
    source = SimpleNamespace(
        job_id=source_id,
        submitted_by="source-owner",
        source_agent_job_id=None,
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="grader",
        source_agent_job_id=source_id,
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
        harbor_job_config={},
        status="failed",
        environment="docker",
        output_dir=str(tmp_path),
    )

    async def get(model, key, **_options):
        """Return the regrade job or its source job by id."""
        if model is not JobSubmission:
            return None
        if key == job_id:
            return job
        return source if key == source_id else None

    from ge_api.services import credentials

    async def list_owner(_session, *, user_id, include_revoked):
        """Return the source owner's revoked key reference."""
        return (
            [
                SimpleNamespace(
                    credential_id=uuid4(),
                    user_id=user_id,
                    secret_ref="ref:source-owner",
                    revoked_at=None,
                )
            ]
            if user_id == "source-owner"
            else []
        )

    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(side_effect=list_owner)
    )
    from ge_api.routers.jobs import get_job_logs

    logs = await get_job_logs(
        SimpleNamespace(user_id="grader", is_admin=False),
        SimpleNamespace(
            get=get,
            scalars=AsyncMock(return_value=[]),
            execute=_empty_execute(),
            close=AsyncMock(),
        ),
        SimpleNamespace(
            settings=None,
            secrets=SimpleNamespace(get=AsyncMock(return_value=source_secret)),
            storage=None,
        ),
        job_id,
    )
    assert logs[0].status == "available"
    assert "source output" in (logs[0].content or "")
    assert source_secret not in (logs[0].content or "")


@pytest.mark.anyio
async def test_a_missing_source_fallback_outage_returns_unavailable(
    tmp_path, monkeypatch
):
    """STA-154: a failed fallback returns unavailable and never reads the log."""
    from ge_api.db.tables import JobSubmission
    from ge_api.routers.jobs import get_job_logs

    source_secret = "OpaqueSource7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"
    source_id, job_id = uuid4(), uuid4()
    (tmp_path / "harbor.log").write_text(f"source output {source_secret}")
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="grader",
        source_agent_job_id=source_id,
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
        harbor_job_config={},
        status="failed",
        environment="docker",
        output_dir=str(tmp_path),
    )

    async def get(model, key, **_options):
        """Return the regrade job and no source job."""
        return job if model is JobSubmission and key == job_id else None

    from ge_api.services import credentials

    async def outage(_session, *, user_id, include_revoked):
        """Fail like an unreachable database or vault."""
        raise OSError("vault down")

    monkeypatch.setattr(credentials, "list_credentials", AsyncMock(side_effect=outage))
    logs = await get_job_logs(
        SimpleNamespace(user_id="grader", is_admin=False),
        SimpleNamespace(
            get=get,
            scalars=AsyncMock(return_value=[]),
            execute=_empty_execute(),
            close=AsyncMock(),
        ),
        SimpleNamespace(
            settings=None, secrets=SimpleNamespace(get=AsyncMock()), storage=None
        ),
        job_id,
    )
    assert [log.status for log in logs] == ["unavailable"]
    assert logs[0].content is None


@pytest.mark.anyio
async def test_null_submitter_still_masks_bound_vault_credentials(monkeypatch):
    """A run whose submitter is NULL still masks any live bound vault credentials."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import job_logs
    from ge_core.models.credential import CredentialRole

    opaque = "NulSub0pAqUeK3y9mLx2Qv7Wz4Tn8Rp"
    job_id = uuid4()
    credential_id = uuid4()
    credential = SimpleNamespace(
        credential_id=credential_id,
        user_id="deleted-owner",
        revoked_at=None,
        secret_ref="vault:bound-opaque",
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by=None,
        source_agent_job_id=None,
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: (
            credential_id if role is CredentialRole.AGENT else None
        ),
    )

    async def get(model, key, **_options):
        """Return the job or bound credential by id."""
        return job if model is JobSubmission else credential

    async def vault(ref):
        """Return the opaque bound credential secret."""
        assert ref == "vault:bound-opaque"
        return opaque

    session = SimpleNamespace(get=get, execute=_empty_execute())
    store = SimpleNamespace(get=vault)

    scrubber, _ = await job_logs.credential_scrubber(session, store, job)
    assert opaque not in scrubber(f"leaked {opaque}")


@pytest.mark.anyio
async def test_running_docker_job_streams_its_growing_log(tmp_path):
    """A running docker job's `harbor.log` is read as it grows, marked
    streaming, and scrubbed like any other read (414 layer 3)."""
    from ge_api.services import job_logs

    job_id = uuid4()
    output = tmp_path / "jobs" / str(job_id)
    output.mkdir(parents=True)
    (tmp_path / "harbor.log").write_text("boot\nkey sk-test-1234567890abcdef\n")
    job = SimpleNamespace(
        environment="docker", status="running", output_dir=str(output), job_id=job_id
    )
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert logs[0].status == "available"
    assert logs[0].streaming is True
    assert "sk-test-1234567890abcdef" not in (logs[0].content or "")
    assert "boot" in (logs[0].content or "")


async def _running_batch_job(tmp_path, monkeypatch, tail: bytes | None):
    """445: the VM pushes `harbor.log.tail` to its bucket and the API reads it there;
    the job's `output_dir` names a worker folder that does not exist."""
    import json

    from ge_api.services import job_logs
    from ge_core.gcp_batch.objects import LocalNamedObjectStore
    from ge_core.live_relay import LOG_TAIL_NAME, live_prefix

    job = SimpleNamespace(
        environment="gcpbatch",
        status="running",
        output_dir=str(tmp_path / "worker" / "never-created"),
        job_id=uuid4(),
        external_ref=json.dumps({"bucket": "ge-dev-batch", "project": "ge-dev"}),
    )
    store = LocalNamedObjectStore(tmp_path / "bucket")
    if tail is not None:
        await store.write(f"{live_prefix(job.job_id, 'agent')}{LOG_TAIL_NAME}", tail)
    monkeypatch.setattr(job_logs, "phase_named_store", AsyncMock(return_value=store))
    return job


async def test_running_batch_job_streams_the_relayed_log_tail(tmp_path, monkeypatch):
    """Rewritten for 445 (was: the worker's pulled file): the streaming agent-phase
    log is the bucket object, scrubbed, with no worker disk involved."""
    from ge_api.services import job_logs

    job = await _running_batch_job(
        tmp_path, monkeypatch, b"vm boot\nkey sk-test-1234567890abcdef\n"
    )
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert [log.phase for log in logs] == ["agent"]
    assert logs[0].status == "available" and logs[0].streaming is True
    assert "sk-test-1234567890abcdef" not in (logs[0].content or "")
    assert "vm boot" in (logs[0].content or "")
    assert not (tmp_path / "worker").exists()


async def test_a_full_relayed_window_drops_its_cut_first_line(tmp_path, monkeypatch):
    """Codex security (PR 424): a VM image from before 414 layer 3 pushes the
    raw last 256 KiB, so the window can open mid-credential; the API drops
    that cut line itself. Red before: the key's tail reached the response."""
    from ge_api.services import job_logs
    from ge_core.live_relay import LOG_TAIL_BYTES

    # "key sk-test-" fell before the window; only the key's tail is in it.
    head = b"1234567890abcdef\n"
    padding = b"x" * 63 + b"\n"
    body = head + padding * ((LOG_TAIL_BYTES - len(head)) // len(padding))
    body = body + b"y" * (LOG_TAIL_BYTES - len(body) - 1) + b"\n"
    assert len(body) == LOG_TAIL_BYTES
    job = await _running_batch_job(tmp_path, monkeypatch, body)
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert logs[0].status == "available"
    assert "1234567890abcdef" not in (logs[0].content or "")
    assert (logs[0].content or "").startswith("x")


async def test_running_batch_job_before_the_first_push_is_pending(
    tmp_path, monkeypatch
):
    from ge_api.services import job_logs

    job = await _running_batch_job(tmp_path, monkeypatch, None)
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [("agent", "pending")]


async def test_running_batch_job_with_no_handle_yet_is_pending(tmp_path, monkeypatch):
    from ge_api.services import job_logs

    job = await _running_batch_job(tmp_path, monkeypatch, None)
    job.external_ref = None
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [("agent", "pending")]
    job_logs.phase_named_store.assert_not_awaited()


async def test_a_relayed_tail_in_a_bucket_this_estate_cannot_open_is_unavailable(
    tmp_path, monkeypatch
):
    from ge_api.services import job_logs

    job = await _running_batch_job(tmp_path, monkeypatch, b"vm boot\n")
    monkeypatch.setattr(
        job_logs,
        "phase_named_store",
        AsyncMock(side_effect=ValueError("phase storage does not match")),
    )
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [("agent", "unavailable")]


@pytest.mark.anyio
async def test_lane_output_storage_opens_the_default_bucket_for_a_docker_job(
    tmp_path,
) -> None:
    """457: the docker lane needs no batch handle -- `lane_output_storage_for`
    opens this deployment's own bucket directly, unlike gcpbatch's `external_ref`."""
    from ge_api.services.job_logs import lane_output_storage_for
    from ge_core.config import Settings, StorageSettings

    settings = Settings(storage=StorageSettings(root=tmp_path / "blobs"))
    job = SimpleNamespace(environment="docker", external_ref=None)
    open_phase = lane_output_storage_for(settings)

    storage = await open_phase(job, "grader")

    assert storage is not None
    stored = await storage.put_bytes(b"docker lane payload")
    assert await storage.exists(stored.digest)


@pytest.mark.anyio
async def test_a_shipped_docker_job_serves_its_log_from_the_bucket(tmp_path) -> None:
    """457: on a host without the folder, `harbor.log` is read from the shipped tree
    (`<job_dir>/harbor.log` beside `jobs/<job_id>`, as `ship_run_folder` uploads it)."""
    import shutil

    from ge_api.services import job_logs
    from ge_core.adapters.factory import build_object_storage
    from ge_core.config import Settings, StorageSettings
    from ge_core.ports.runner import RunStatus

    settings = Settings(storage=StorageSettings(root=tmp_path / "blobs"))
    job_id = uuid4()
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: trial finished\n")
    stored = await build_object_storage(settings).put_dir_layered(job_dir)
    shutil.rmtree(job_dir)
    job = SimpleNamespace(
        job_id=job_id,
        environment="docker",
        status=RunStatus.SUCCEEDED,
        terminal_status=RunStatus.SUCCEEDED,
        output_dir=str(output_dir),
        external_ref=None,
    )
    phases = [SimpleNamespace(phase="grader", output_digest=stored.digest)]

    logs = await job_logs.read_job_logs(job, phases, settings, None, lambda text: text)

    assert [log.status for log in logs] == ["available"]
    assert "harbor: trial finished" in (logs[0].content or "")


async def test_a_purged_docker_jobs_shipped_log_is_not_served(tmp_path) -> None:
    """459: the same shipped tree as the test above, but the job is purged --
    the log route must answer as it does for a job with no output at all."""
    import shutil

    from ge_api.services import job_logs
    from ge_core.adapters.factory import build_object_storage
    from ge_core.config import Settings, StorageSettings
    from ge_core.ports.runner import RunStatus

    settings = Settings(storage=StorageSettings(root=tmp_path / "blobs"))
    job_id = uuid4()
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (output_dir / "result.json").write_text("{}")
    (job_dir / "harbor.log").write_text("harbor: trial finished\n")
    stored = await build_object_storage(settings).put_dir_layered(job_dir)
    shutil.rmtree(job_dir)
    job = SimpleNamespace(
        job_id=job_id,
        environment="docker",
        status=RunStatus.SUCCEEDED,
        terminal_status=RunStatus.SUCCEEDED,
        output_dir=str(output_dir),
        external_ref=None,
        purged_at=datetime.now(UTC),
    )
    phases = [SimpleNamespace(phase="grader", output_digest=stored.digest)]

    logs = await job_logs.read_job_logs(job, phases, settings, None, lambda text: text)

    assert [log.status for log in logs] == ["missing"]


@pytest.mark.anyio
async def test_log_route_serves_a_shipped_docker_job_once_the_folder_is_gone(
    tmp_path,
) -> None:
    """457: `GET /jobs/{id}/logs` still works once `_ship_local_output` removes
    the folder -- the same tree `test_a_shipped_docker_job_serves_its_log_from_
    the_bucket` proves at the service layer, exercised through the route."""
    import shutil

    from ge_core.config import Settings, StorageSettings
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: shipped and gone\n")
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(job_dir)
    shutil.rmtree(job_dir)
    job = SimpleNamespace(
        job_id=job_id,
        log_redaction_by_pattern=False,
        submitted_by="owner",
        gateway_route=None,
        status=RunStatus.SUCCEEDED,
        terminal_status=RunStatus.SUCCEEDED,
        credential_for=lambda role: None,
        environment="docker",
        output_dir=str(output_dir),
        external_ref=None,
    )
    phase = SimpleNamespace(phase="grader", output_digest=stored.digest)

    async def scalars(stmt):  # noqa: ANN001 -- only the phases query names a job
        return [phase] if "job_provider_phases" in str(stmt).lower() else []

    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(return_value=job),
        scalars=scalars,
        execute=_empty_execute(),
    )
    settings = Settings(storage=StorageSettings(root=tmp_path / "cas"))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner", is_admin=False
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=settings, secrets=None, storage=storage
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")

    assert response.status_code == 200, response.text
    assert response.json()[0]["content"] == "harbor: shipped and gone\n"


@pytest.mark.anyio
async def test_a_local_lane_read_borrows_the_applications_storage(tmp_path) -> None:
    """PR 451 Codex P1: every read built a `GcsStorage`, whose constructor validates
    the bucket with blocking retries; the resolver then closed it."""
    from ge_api.services.job_logs import lane_output_storage_for
    from ge_core.config import Settings, StorageSettings

    class Owned(LocalFileStorage):
        closed = False

        async def close(self) -> None:
            self.closed = True

    owned = Owned(tmp_path / "blobs")
    stored = await owned.put_bytes(b"shipped")
    settings = Settings(storage=StorageSettings(root=tmp_path / "elsewhere"))
    open_phase = lane_output_storage_for(settings, default_storage=owned)

    lent = await open_phase(SimpleNamespace(environment="docker"), "grader")

    assert lent is not None and await lent.exists(stored.digest)
    # The readers close what they open (`run_outputs`); a lent storage offers no close.
    assert getattr(lent, "close", None) is None
    assert owned.closed is False


@pytest.mark.anyio
async def test_a_failing_storage_close_keeps_the_shipped_log(
    tmp_path, monkeypatch
) -> None:
    """PR 451 CodeRabbit: `close()` raising in `finally` replaced a good log result."""
    import shutil

    from ge_api.services import job_logs
    from ge_core.ports.runner import RunStatus

    class BadClose(LocalFileStorage):
        async def close(self) -> None:
            raise RuntimeError("socket already closed")

    storage = BadClose(tmp_path / "blobs")
    job_id = uuid4()
    job_dir = tmp_path / "runs" / str(job_id)
    output_dir = job_dir / "jobs" / str(job_id)
    output_dir.mkdir(parents=True)
    (job_dir / "harbor.log").write_text("harbor: trial finished\n")
    stored = await storage.put_dir_layered(job_dir)
    shutil.rmtree(job_dir)
    monkeypatch.setattr(job_logs, "build_object_storage", lambda _settings: storage)
    job = SimpleNamespace(
        job_id=job_id,
        environment="docker",
        status=RunStatus.SUCCEEDED,
        terminal_status=RunStatus.SUCCEEDED,
        output_dir=str(output_dir),
        external_ref=None,
    )
    phases = [SimpleNamespace(phase="grader", output_digest=stored.digest)]

    logs = await job_logs.read_job_logs(job, phases, None, None, lambda text: text)

    assert [log.status for log in logs] == ["available"]


@pytest.mark.anyio
async def test_phase_cleanup_failure_does_not_hide_other_logs(tmp_path, monkeypatch):
    """Phase cleanup failure does not hide other logs."""
    import json

    from ge_api.services import job_logs

    source = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("retained phase diagnostic")
    stored = await source.put_dir_layered(output)
    bad = SimpleNamespace(
        get_prefix=source.get_prefix,
        open_reader=source.open_reader,
        close=AsyncMock(side_effect=OSError("cleanup failed")),
    )
    good = SimpleNamespace(
        get_prefix=source.get_prefix,
        open_reader=source.open_reader,
        close=AsyncMock(),
    )
    monkeypatch.setattr(job_logs, "phase_storage", AsyncMock(side_effect=[bad, good]))
    job = SimpleNamespace(
        job_id=uuid4(),
        environment="gcpbatch",
        external_ref=json.dumps(
            {
                "agent": {"output_digest": stored.digest},
                "grader": {"output_digest": stored.digest},
            }
        ),
    )
    logs = await job_logs.read_job_logs(job, [], None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [
        ("agent", "unavailable"),
        ("grader", "available"),
    ]
    assert logs[1].content == "retained phase diagnostic"
    good.close.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("available", [False, True])
@pytest.mark.parametrize("released", [False, True])
async def test_gateway_key_is_exactly_scrubbed_or_cloud_preview_refused(
    tmp_path, monkeypatch, available, released
):
    """Gateway key is exactly scrubbed or cloud preview refused."""
    import json

    from ge_api.services import job_logs
    from ge_core.ports.secrets import SecretNotFound

    key = "sk-" + "Ab9cD8eF7gH6iJ5kL4mN3oP2qR1sT0uV"
    shaped = "sk-" + "Zy8xW7vU6tS5rQ4pO3nM2lK1jI0hG9fE"
    source = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text(f"agent diagnostic x{key} {shaped}")
    assert key in scrub("x" + key)
    stored = await source.put_dir_layered(output)
    factory = AsyncMock(
        return_value=SimpleNamespace(
            get_prefix=source.get_prefix,
            open_reader=source.open_reader,
            close=AsyncMock(),
        )
    )
    monkeypatch.setattr(job_logs, "phase_storage", factory)
    job_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        log_redaction_by_pattern=False,
        submitted_by="owner",
        environment="gcpbatch",
        status="running",
        credential_for=lambda role: None,
        gateway_route=SimpleNamespace(
            job_id=job_id,
            secret_ref="this-job-key",
            released_at="released" if released else None,
        ),
        external_ref=json.dumps({"agent": {"output_digest": stored.digest}}),
    )
    session = SimpleNamespace(
        close=AsyncMock(),
        get=AsyncMock(return_value=job),
        scalars=AsyncMock(return_value=[]),
        execute=_empty_execute(),
    )
    store = SimpleNamespace(get=AsyncMock(return_value=key))
    if not available:
        store.get.side_effect = SecretNotFound("this-job-key")
    settings = SimpleNamespace(
        gcpbatch=SimpleNamespace(model_dump_json=lambda: "test-estate")
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner", is_admin=False
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(
        settings=settings, secrets=store, storage=None
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")
    assert response.status_code == 200
    assert response.json()[0]["status"] == "available"
    assert "agent diagnostic" in response.json()[0]["content"]
    store.get.assert_awaited_once_with("this-job-key")
    assert shaped not in response.text
    if available:
        assert key not in response.text


@pytest.mark.anyio
async def test_job_logs_include_retained_trial_traceback_for_local_and_cloud(tmp_path):
    from ge_cli_core.scrubber import Scrubber

    secret = "originalOpaqueToken-" + "aB7cD9eF2" * 5
    output = tmp_path / "output"
    trial = output / "trial-one"
    trial.mkdir(parents=True)
    (output / "harbor.log").write_text("RuntimeError: 1 trial failed")
    (output / "job.log").write_text("Starting trial")
    (trial / "trial.log").write_text("Docker pull access denied " + secret)
    (trial / "exception.txt").write_text("Traceback: environment startup failed")
    (trial / "config.json").write_text("DO NOT EXPOSE CONFIG")
    storage = LocalFileStorage(tmp_path / "cas")
    retained = await storage.put_dir_layered(output)
    for log in (
        local_log(
            SimpleNamespace(job_id=uuid4(), output_dir=str(output)), Scrubber([secret])
        ),
        await retained_log(storage, retained.digest, "agent", Scrubber([secret])),
    ):
        assert log.status == "available"
        assert "Docker pull access denied" in log.content
        assert "Traceback: environment startup failed" in log.content
        assert secret not in log.content
        assert "DO NOT EXPOSE CONFIG" not in log.content


@pytest.mark.anyio
async def test_captured_context_scrubs_original_tokens_without_current_credentials(
    monkeypatch,
):
    import json

    from ge_api.services import job_logs

    token = "originalOpaqueToken-" + "xY9aB7cD3" * 5
    material = json.dumps({"tokens": {"access_token": token}})
    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=["cap-ref"])
    )
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        AsyncMock(return_value=[material]),
    )
    session = SimpleNamespace(
        get=AsyncMock(side_effect=AssertionError("must not read rotated metadata")),
        execute=_empty_execute(),
    )
    store = SimpleNamespace(
        get=AsyncMock(side_effect=AssertionError("must not read deleted gateway key"))
    )
    scrubber, _ = await job_logs.credential_scrubber(
        session, store, SimpleNamespace(job_id=uuid4(), log_redaction_by_pattern=False)
    )
    assert token not in scrubber("Docker failed with x" + token)
    assert "Docker failed" in scrubber("Docker failed with x" + token)


@pytest.mark.anyio
async def test_companion_log_budget_is_aggregate(tmp_path, monkeypatch):
    from ge_api.services import job_logs

    monkeypatch.setattr(job_logs, "MAX_SOURCE_BYTES", 100)
    output = tmp_path / "output"
    trial = output / "trial-one"
    trial.mkdir(parents=True)
    (output / "harbor.log").write_text("x" * 60)
    (trial / "exception.txt").write_text("y" * 60)
    storage = LocalFileStorage(tmp_path / "cas")
    retained = await storage.put_dir_layered(output)
    assert (
        local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(output))).status
        == "too_large"
    )
    assert (await retained_log(storage, retained.digest, "agent")).status == "too_large"


@pytest.mark.anyio
async def test_trial_diagnostics_remain_readable_without_harbor_stdout(tmp_path):
    output = tmp_path / "snapshot"
    trial = output / "trial-1"
    trial.mkdir(parents=True)
    (trial / "exception.txt").write_text("RuntimeError: pull access denied")
    storage = LocalFileStorage(tmp_path / "cas")
    stored = await storage.put_dir_layered(output)
    logs = [
        local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(output))),
        await retained_log(storage, stored.digest, "agent"),
    ]
    for log in logs:
        assert log.status == "available"
        assert "trial-1/exception.txt" in log.content
        assert "RuntimeError: pull access denied" in log.content


@pytest.mark.parametrize("filename", ["trial.log", "exception.txt"])
def test_local_diagnostic_fifo_is_refused_without_opening(
    tmp_path, monkeypatch, filename
):
    import os
    from unittest.mock import Mock

    from ge_api.services import job_logs

    trial = tmp_path / "trial"
    trial.mkdir()
    os.mkfifo(trial / filename)
    opened = Mock(side_effect=AssertionError("a FIFO must never be opened"))
    monkeypatch.setattr(job_logs.os, "open", opened)
    with pytest.raises(ValueError, match="regular file"):
        local_log(SimpleNamespace(job_id=uuid4(), output_dir=str(tmp_path)))
    opened.assert_not_called()


def test_local_log_rechecks_file_type_after_open_without_blocking(
    tmp_path, monkeypatch
):
    import os

    from ge_api.services import job_logs

    path = tmp_path / "trial.log"
    path.write_text("regular at inspection")
    open_file = os.open

    def replace_with_fifo(candidate, flags):
        assert flags & os.O_NONBLOCK and flags & os.O_NOFOLLOW
        path.unlink()
        os.mkfifo(path)
        return open_file(candidate, flags)

    monkeypatch.setattr(job_logs.os, "open", replace_with_fifo)
    with pytest.raises(ValueError, match="regular file"):
        job_logs.read_local_log_file(path, 100)


@pytest.mark.anyio
@pytest.mark.parametrize("with_root", [True, False])
async def test_excess_companion_files_keep_bounded_diagnostics(
    tmp_path, monkeypatch, with_root
):
    from ge_api.services import job_logs
    from ge_cli_core.scrubber import Scrubber

    monkeypatch.setattr(job_logs, "MAX_LOG_FILES", 3)
    secret = "originalOpaqueToken-" + "aB7cD9eF2" * 5
    output = tmp_path / "output"
    output.mkdir()
    if with_root:
        (output / "harbor.log").write_text("Root failure " + secret)
    for index in range(8):
        trial = output / f"trial-{index}"
        trial.mkdir()
        (trial / "trial.log").write_text("Trial failure " + secret)
    storage = LocalFileStorage(tmp_path / "cas")
    retained = await storage.put_dir_layered(output)

    for log in (
        local_log(
            SimpleNamespace(job_id=uuid4(), output_dir=str(output)), Scrubber([secret])
        ),
        await retained_log(storage, retained.digest, "agent", Scrubber([secret])),
    ):
        assert log.status == "available"
        assert log.truncated
        assert secret not in log.content
        assert ("Root failure" if with_root else "Trial failure") in log.content
        assert log.content.count("failure") <= 3


async def test_streaming_reads_drop_the_unterminated_last_line(tmp_path, monkeypatch):
    """A running log's last line may be mid-write; a half-written credential
    would not match the scrubber, so streaming reads stop at the last newline."""
    from ge_api.services import job_logs

    job_id = uuid4()
    output = tmp_path / "jobs" / str(job_id)
    output.mkdir(parents=True)
    (tmp_path / "harbor.log").write_text("boot\nkey sk-test-12")
    docker = SimpleNamespace(
        environment="docker", status="running", output_dir=str(output), job_id=job_id
    )
    logs = await job_logs.read_job_logs(docker, [], None, None, scrub)
    assert logs[0].content == "boot\n"

    batch = await _running_batch_job(tmp_path, monkeypatch, b"vm boot\nkey sk-test-12")
    logs = await job_logs.read_job_logs(batch, [], None, None, scrub)
    assert logs[0].content == "vm boot\n"


async def test_running_batch_job_lists_the_agent_phase_once_while_its_digest_is_pending(
    tmp_path,
):
    """A running handle already names the agent phase with no digest yet; the
    streaming row stands in for it, never beside a `missing` twin (Codex, 418)."""
    from ge_api.services import job_logs

    job = SimpleNamespace(
        environment="gcpbatch",
        status="running",
        output_dir=str(tmp_path / "grader" / "jobs" / "job"),
        job_id=uuid4(),
        external_ref=None,
    )
    phases = [SimpleNamespace(phase="agent", output_digest=None)]
    logs = await job_logs.read_job_logs(job, phases, None, None, scrub)
    assert [(log.phase, log.status) for log in logs] == [("agent", "pending")]


async def test_only_an_active_run_streams_its_log(tmp_path):
    """A pending job, or a running one whose terminal checkpoint is durable,
    is not producing logs: its read is a plain read (CodeRabbit, 418)."""
    from ge_api.services import job_logs

    job_id = uuid4()
    output = tmp_path / "jobs" / str(job_id)
    output.mkdir(parents=True)
    (tmp_path / "harbor.log").write_text("boot\n")
    pending = SimpleNamespace(
        environment="docker", status="pending", output_dir=str(output), job_id=job_id
    )
    checkpointed = SimpleNamespace(
        environment="docker",
        status="running",
        terminal_status="succeeded",
        output_dir=str(output),
        job_id=job_id,
    )
    for job in (pending, checkpointed):
        logs = await job_logs.read_job_logs(job, [], None, None, scrub)
        assert logs[0].status == "available"
        assert logs[0].streaming is False


@pytest.mark.anyio
async def test_a_tree_over_the_source_cap_is_too_large_with_no_log_transferred(
    tmp_path, monkeypatch
):
    """SN-U8: the manifest's sizes decide `too_large`; no log object is read."""
    from ge_api.services import job_logs

    monkeypatch.setattr(job_logs, "MAX_SOURCE_BYTES", 100)
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("x" * 60)
    (output / "exception.txt").write_text("y" * 60)
    stored = await storage.put_dir_layered(output)
    opened: list[str] = []
    real_open = storage.open_reader
    real_prefix = storage.get_prefix

    def recording_open(digest, **kwargs):
        """Record each object opened, then open it."""
        opened.append(digest)
        return real_open(digest, **kwargs)

    async def recording_prefix(digest, max_bytes):
        """Record each prefix read of another object, then read it."""
        if digest != stored.digest:
            opened.append(digest)
        return await real_prefix(digest, max_bytes)

    monkeypatch.setattr(storage, "open_reader", recording_open)
    monkeypatch.setattr(storage, "get_prefix", recording_prefix)

    log = await retained_log(storage, stored.digest, "agent")

    assert log.status == "too_large"
    assert opened == []


@pytest.mark.anyio
async def test_a_corrupt_log_object_is_refused_by_its_digest(tmp_path):
    """A corrupt log object is refused by its digest."""
    from ge_core.layer_manifest import decode_layer_manifest

    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    (output / "harbor.log").write_text("the real log\n")
    stored = await storage.put_dir_layered(output)
    [entry] = [
        e
        for e in decode_layer_manifest(await storage.get_bytes(stored.digest))
        if e.path == "harbor.log"
    ]
    storage._path_for(entry.digest).write_bytes(b"a forged log\n")

    with pytest.raises(ValueError, match="invalid log digest"):
        await retained_log(storage, stored.digest, "agent")


@pytest.mark.anyio
async def test_a_large_log_and_its_diagnostics_combine_as_the_whole_text_does(
    tmp_path, monkeypatch
):
    """SN-U8 golden: a 20 MiB harbor.log (every size cut by 256) and two diagnostic
    files return what scrubbing the whole combined text and cutting its tail returns."""
    from ge_api.services import job_logs
    from ge_api.services.job_logs import combined_log

    scale = 256
    monkeypatch.setattr(job_logs, "MAX_LOG_BYTES", MAX_LOG_BYTES // scale)
    monkeypatch.setattr(
        job_logs, "MAX_SOURCE_BYTES", job_logs.MAX_SOURCE_BYTES // scale
    )
    secret = "sk-ant-api03-" + "aB3dE5fG7h" * 10
    storage = LocalFileStorage(tmp_path / "cas")
    output = tmp_path / "output"
    output.mkdir()
    line = b"step ok " + b"z" * 120 + b"\n"
    harbor = (
        line * (20 * 1024 * 1024 // scale // len(line)) + f"key={secret}\n".encode()
    )
    (output / "harbor.log").write_bytes(harbor)
    (output / "job.log").write_bytes(b"job log\n")
    (output / "exception.txt").write_bytes(f"Traceback: {secret}\n".encode())
    stored = await storage.put_dir_layered(output)

    log = await retained_log(storage, stored.digest, "agent")

    expected = combined_log(
        [
            ("harbor.log", harbor),
            ("exception.txt", (output / "exception.txt").read_bytes()),
            ("job.log", b"job log\n"),
        ],
        "agent",
        scrub,
    )
    assert log == expected
    assert secret not in (log.content or "")


def _u9_settings() -> SimpleNamespace:
    """Settings shaped as `Settings` carries them: the batch estate and a GCS CAS."""
    from ge_core.config import StorageBackend, StorageSettings

    return SimpleNamespace(
        gcpbatch=SimpleNamespace(
            project="project",
            bucket="project-batch",
            worker_service_account="ge-batch-worker@project.iam.gserviceaccount.com",
        ),
        storage=StorageSettings(
            backend=StorageBackend.GCS,
            bucket="project-cas",
            project="project",
            signing_service_account="signer@project.iam.gserviceaccount.com",
        ),
    )


def _u9_job(trees_bucket: str | None) -> SimpleNamespace:
    """A gcpbatch row whose `external_ref` is the handle the runner writes."""
    from uuid import uuid4

    from ge_core.gcp_batch.handle import GcpBatchHandle, PhaseRecord
    from ge_core.gcp_batch.manifest import CasLocation

    handle = GcpBatchHandle(
        job_id=uuid4(),
        project="project",
        region="us-east1",
        bucket="project-batch",
        agent=PhaseRecord(),
        trees=(
            CasLocation(bucket=trees_bucket, project="project")
            if trees_bucket
            else None
        ),
    )
    return SimpleNamespace(
        environment="gcpbatch", external_ref=handle.model_dump_json()
    )


@pytest.mark.parametrize("trees_bucket", ["project-cas", None])
async def test_phase_trees_open_in_the_shared_cas(
    monkeypatch: pytest.MonkeyPatch, trees_bucket
) -> None:
    """U9: a run's trees are in the shared CAS whether its handle records it or (a
    pre-U9 run, copied in) not; #710 removed the batch-bucket fallback."""
    from unittest.mock import Mock

    from ge_api.services.job_logs import phase_storage

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))

    settings = _u9_settings()
    settings.storage.http_pool_size = 1000
    storage = await phase_storage(settings, _u9_job(trees_bucket), "agent")
    await storage.close()

    client.bucket.assert_called_with("project-cas")
    prefix, adapter = client._http.mount.call_args.args
    assert prefix == "https://"
    assert adapter.poolmanager.connection_pool_kw["maxsize"] == 1000


async def test_phase_trees_outside_this_estate_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """U9: the handle names where trees are, so it is checked like the bucket is."""
    from unittest.mock import Mock

    from ge_api.services.job_logs import phase_storage

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=Mock()))

    with pytest.raises(ValueError, match="estate"):
        await phase_storage(_u9_settings(), _u9_job("someone-elses-cas"), "agent")


async def test_trees_outside_this_estate_close_the_client_they_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex PR 620: the estate refusal returns no store, so it closes the client."""
    from unittest.mock import Mock

    from ge_api.services.job_logs import phase_storage

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))

    with pytest.raises(ValueError, match="estate"):
        await phase_storage(_u9_settings(), _u9_job("someone-elses-cas"), "agent")

    client.close.assert_called_once()


async def test_a_legacy_job_opens_its_trees_only_in_the_cas(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#710: with no migration flag, a pre-U9 run's trees open in the CAS and the
    batch bucket is never probed, even when it would report the digest present."""
    import json
    from unittest.mock import Mock

    from ge_api.services.job_logs import phase_storage

    monkeypatch.setattr(
        "ge_core.gcp_batch.credentials.worker_credentials", lambda _: object()
    )
    client = Mock()
    buckets: dict[str, Mock] = {}
    client.bucket.side_effect = lambda name: buckets.setdefault(name, Mock())
    monkeypatch.setattr("google.cloud.storage.Client", Mock(return_value=client))

    async def present(self, digest: str) -> bool:
        """Any probe would find the digest; none must be made of the batch bucket."""
        return True

    monkeypatch.setattr("ge_core.adapters.gcs_storage.GcsStorage.exists", present)
    job = _u9_job(None)
    reference = json.loads(job.external_ref)
    reference["agent"]["output_digest"] = "sha256:" + "a" * 64
    job.external_ref = json.dumps(reference)

    storage = await phase_storage(_u9_settings(), job, "agent")

    assert storage._bucket is buckets["project-cas"]  # noqa: SLF001
    assert "project-batch" not in buckets
    await storage.close()


@pytest.mark.parametrize("key", ["access_token", "token"])
def test_the_api_scrubber_masks_a_shapeless_token_printed_bare_from_a_sign_in_file(
    key: str,
) -> None:
    """The API masks a sign-in file's own token in a served log or file, as the worker's
    scrubbers do, though it has no known prefix or JWT shape."""
    import json

    from ge_api.services.job_logs import scrubber_for_materials

    token = "opaque-meta-token-0123456789abcdefghijklmnop"
    blob = json.dumps({"providers": {"meta": {"mechanism": "oauth", key: token}}})

    run, _ = scrubber_for_materials([blob])

    assert run(f"printed: {token}") == "printed: [redacted:credential]"
    assert run(f"printed: {blob}") == "printed: [redacted:credential]"


@pytest.mark.anyio
async def test_gateway_secret_registry_covers_both_route_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every gateway secret-ref column registered in `_SECRET_REFERENCE_COLUMNS` on both
    route tables is resolved without hardcoding role names."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from ge_api.db.tables import JobGatewayRoute, PluginRunGatewayRoute
    from ge_api.services import credentials, job_logs

    assert credentials.secret_reference_attributes(JobGatewayRoute) == (
        "secret_ref",
        "judge_secret_ref",
    )
    assert credentials.secret_reference_attributes(PluginRunGatewayRoute) == (
        "secret_ref",
    )

    # Simulate a third role column added to the registry without editing job_logs.
    extra_col = SimpleNamespace(class_=JobGatewayRoute, key="critic_secret_ref")
    monkeypatch.setattr(
        credentials,
        "_SECRET_REFERENCE_COLUMNS",
        (*credentials._SECRET_REFERENCE_COLUMNS, extra_col),
    )
    job_id = uuid4()
    values = {
        "agent-ref": "OpaqueAgentRole7xZ9N2pQ6rT4uV8w",
        "judge-ref": "OpaqueJudgeRole7xZ9N2pQ6rT4uV8w",
        "critic-ref": "OpaqueCriticRole7xZ9N2pQ6rT4uV8w",
        "plugin-ref": "OpaquePluginRole7xZ9N2pQ6rT4uV8w",
    }
    job = SimpleNamespace(
        job_id=job_id,
        gateway_route=SimpleNamespace(
            job_id=job_id,
            secret_ref="agent-ref",
            judge_secret_ref="judge-ref",
            critic_secret_ref="critic-ref",
        ),
    )
    result = SimpleNamespace(all=lambda: [("plugin-ref",)])
    session = SimpleNamespace(execute=AsyncMock(return_value=result))
    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: values[ref]))

    materials = await job_logs.gateway_redaction_materials(session, store, job)

    assert set(materials) == set(values.values())
    assert session.execute.await_count == 1
    _assert_plugin_route_query(session.execute.await_args.args[0], job_id)


@pytest.mark.anyio
async def test_credential_scrubber_masks_judge_gateway_and_plugin_route_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`credential_scrubber` and `run_scrubber` mask `judge_secret_ref`, all
    `PluginRunGatewayRoute` roles in one query, and skip deleted vault secrets."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import job_logs
    from ge_core.ports.secrets import SecretNotFound

    job_id = uuid4()
    agent_gw = "OpaqueAgentGateway7xZ9N2pQ6rT4uV8wA1bC5d"
    judge_gw = "OpaqueJudgeGateway7xZ9N2pQ6rT4uV8wA1bC5d"
    plugin_judge = "OpaquePluginJudge9mLx2Qv7Wz4Tn8pR1sK3y"
    plugin_extra = "OpaquePluginExtra5vH8jM2nB6cF4gD9qW1z"
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        source_agent_job_id=None,
        log_redaction_by_pattern=False,
        credential_for=lambda _role: None,
        gateway_route=SimpleNamespace(
            job_id=job_id,
            secret_ref="vault:agent-gw",
            judge_secret_ref="vault:judge-gw",
        ),
    )
    plugin_rows = SimpleNamespace(
        all=lambda: [("vault:plugin-judge",), ("vault:plugin-extra",)]
    )
    session = SimpleNamespace(
        get=AsyncMock(
            side_effect=lambda model, key, **_opts: (
                job if model is JobSubmission and key == job_id else None
            )
        ),
        execute=AsyncMock(return_value=plugin_rows),
    )
    secrets_map = {
        "vault:agent-gw": agent_gw,
        "vault:judge-gw": judge_gw,
        "vault:plugin-judge": plugin_judge,
        "vault:plugin-extra": plugin_extra,
    }
    from ge_api.services import credentials

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(
        job_logs, "read_job_log_redaction_materials", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(credentials, "list_credentials", AsyncMock(return_value=[]))

    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: secrets_map[ref]))
    scrubber, _ = await job_logs.credential_scrubber(session, store, job)
    text = f"{agent_gw} | {judge_gw} | {plugin_judge} | {plugin_extra}"
    masked = scrubber(text)
    assert agent_gw not in masked
    assert judge_gw not in masked
    assert plugin_judge not in masked
    assert plugin_extra not in masked
    assert session.execute.await_count == 1
    _assert_plugin_route_query(session.execute.await_args.args[0], job_id)

    session.execute.reset_mock()
    run_mask = await job_logs.run_scrubber(session, store, job_id)
    assert run_mask is not None
    assert judge_gw not in run_mask(judge_gw)
    assert plugin_judge not in run_mask(plugin_judge)
    assert session.execute.await_count == 1
    _assert_plugin_route_query(session.execute.await_args.args[0], job_id)

    # Deleted judge vault secrets skip quietly (STA-115).
    async def missing_judge(ref: str) -> str:
        """Raise SecretNotFound for judge refs while keeping agent ref readable."""
        if ref != "vault:agent-gw":
            raise SecretNotFound(ref)
        return agent_gw

    deleted_store = SimpleNamespace(get=AsyncMock(side_effect=missing_judge))
    degraded = await job_logs.run_scrubber(session, deleted_store, job_id)
    assert degraded is not None
    assert agent_gw not in degraded(f"{agent_gw} {judge_gw}")


def _opaque(ref: str) -> str:
    """A value no key shape matches, so only a scrubber holding it masks it."""
    return f"Opaque{ref.title()}7xZ9N2pQ6rT4uV8wA1bC5dE3fG0hJ2kL9mN7"


@pytest.mark.anyio
async def test_a_regrade_reads_each_key_its_two_runs_share_once(monkeypatch):
    """A regrade builds for itself and its source run; their one submitter's keys are
    read once, and `scrubber_secrets` counts those distinct reads."""
    from ge_api import performance
    from ge_api.services import job_logs

    secrets = {ref: _opaque(ref) for ref in ("first", "second")}
    source_id, regrade_id = uuid4(), uuid4()
    rows = {
        job_id: SimpleNamespace(
            job_id=job_id,
            submitted_by="owner",
            gateway_route=None,
            log_redaction_by_pattern=True,
            credential_for=lambda role: None,
            source_agent_job_id=source,
        )
        for job_id, source in ((regrade_id, source_id), (source_id, None))
    }

    from ge_api.services import credentials

    monkeypatch.setattr(
        job_logs, "load_job_log_redaction_refs", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        credentials,
        "list_credentials",
        AsyncMock(
            return_value=[
                SimpleNamespace(
                    credential_id=uuid4(),
                    user_id="owner",
                    secret_ref=ref,
                    revoked_at=None,
                )
                for ref in ("first", "second")
            ]
        ),
    )
    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: secrets[ref]))
    session = SimpleNamespace(
        get=AsyncMock(side_effect=lambda table, job_id, **_: rows[job_id]),
        execute=_empty_execute(),
    )
    timings = performance.RequestTimings()
    token = performance._timings.set(timings)
    try:
        built = await job_logs.build_run_scrubber_with_fingerprint(
            session, store, regrade_id
        )
    finally:
        performance._timings.reset(token)
    assert built is not None
    assert store.get.await_count == timings.scrubber_secrets == 2
    masked = built[0](" ".join(secrets.values()))
    assert not any(secret in masked for secret in secrets.values())


@pytest.mark.anyio
async def test_a_bound_key_is_read_once_beside_its_owners_list(monkeypatch):
    """The run's bound key is also in its submitter's own list; one build reads it
    once."""
    from ge_api.services import credentials, job_logs

    bound, other = (
        SimpleNamespace(
            credential_id=uuid4(), user_id="owner", secret_ref=ref, revoked_at=None
        )
        for ref in ("bound", "other")
    )
    secrets = {ref: _opaque(ref) for ref in ("bound", "other")}
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: bound.credential_id,
    )
    monkeypatch.setattr(
        credentials, "list_credentials", AsyncMock(return_value=[bound, other])
    )
    store = SimpleNamespace(get=AsyncMock(side_effect=lambda ref: secrets[ref]))
    session = SimpleNamespace(
        get=AsyncMock(return_value=bound), execute=_empty_execute()
    )

    scrubber, _ = await job_logs.credential_scrubber(session, store, job)

    assert sorted(call.args[0] for call in store.get.await_args_list) == [
        "bound",
        "other",
    ]
    masked = scrubber(" ".join(secrets.values()))
    assert not any(secret in masked for secret in secrets.values())


class _HeldStore:
    """A vault whose reads each wait until the test lets that read end."""

    def __init__(self) -> None:
        """Start with no reads asked for."""
        self.reads: list[tuple[str, asyncio.Future[str]]] = []

    async def get(self, ref: str) -> str:
        """Record the read, then answer when the test ends it."""
        read = asyncio.get_running_loop().create_future()
        self.reads.append((ref, read))
        return await read

    def end(self, error: Exception | None = None) -> None:
        """End every waiting read: with its secret, or with *error*."""
        for ref, read in self.reads:
            if read.done():
                continue
            if error is None:
                read.set_result(_opaque(ref))
            else:
                read.set_exception(error)


async def _settle() -> None:
    """Let every task that can run do so."""
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
def owner_build(monkeypatch):
    """Start a build, in its own task and request, for a new run of one owner with two
    saved keys; the task answers the scrubber and that request's counts."""
    from ge_api import performance
    from ge_api.services import credentials, job_logs

    keys = [
        SimpleNamespace(
            credential_id=uuid4(), user_id="owner", secret_ref=ref, revoked_at=None
        )
        for ref in ("first", "second")
    ]
    monkeypatch.setattr(credentials, "list_credentials", AsyncMock(return_value=keys))

    def start(store, gateway_ref: str | None = None) -> asyncio.Task:
        """Build for one run on *store*, whose gateway key is at *gateway_ref*."""
        job_id = uuid4()
        route = SimpleNamespace(job_id=job_id, secret_ref=gateway_ref)
        job = SimpleNamespace(
            job_id=job_id,
            submitted_by="owner",
            gateway_route=route if gateway_ref else None,
            log_redaction_by_pattern=True,
            credential_for=lambda role: None,
        )
        session = SimpleNamespace(
            get=AsyncMock(), execute=_empty_execute(), scalar=AsyncMock()
        )

        async def build():
            """One request: its own counts around the real build."""
            timings = performance.RequestTimings()
            performance._timings.set(timings)
            scrubber, _ = await job_logs.credential_scrubber(session, store, job)
            return scrubber, (timings.scrubber_secrets, timings.scrubber_shared)

        return asyncio.create_task(build())

    return start


_BOTH_KEYS = f"{_opaque('first')} {_opaque('second')}"


def _masks_both(scrubber) -> bool:
    """Whether *scrubber* hides both of the owner's saved keys."""
    masked = scrubber(_BOTH_KEYS)
    return _opaque("first") not in masked and _opaque("second") not in masked


@pytest.mark.anyio
async def test_builds_at_once_share_the_saved_key_reads_still_running(owner_build):
    """Three runs' builds overlap: each of the owner's keys is read once, every build
    masks both, and each request counts what it read apart from what it shared."""
    from ge_api.services import job_logs

    store = _HeldStore()
    builds = [owner_build(store) for _ in range(3)]
    await _settle()
    assert sorted(ref for ref, _ in store.reads) == ["first", "second"]
    store.end()
    done = await asyncio.gather(*builds)
    assert all(_masks_both(scrubber) for scrubber, _ in done)
    assert [counts for _, counts in done] == [(2, 0), (0, 2), (0, 2)]
    assert job_logs._SAVED_KEY_READS == {}


@pytest.mark.anyio
async def test_a_build_after_the_read_ended_reads_the_keys_again(owner_build):
    """No secret outlives its read: the next build asks the vault again."""
    store = _HeldStore()
    for reads in (2, 4):
        build = owner_build(store)
        await _settle()
        assert len(store.reads) == reads
        store.end()
        scrubber, counts = await build
        assert _masks_both(scrubber)
        assert counts == (2, 0)


@pytest.mark.anyio
async def test_a_build_reads_for_itself_when_the_shared_read_fails(owner_build):
    """An outage in one build's read fails that build alone: the one that waited reads
    each key itself, once, and masks both."""
    store = _HeldStore()
    first, second = owner_build(store), owner_build(store)
    await _settle()
    store.end(OSError("down"))
    await _settle()
    assert [ref for ref, _ in store.reads] == ["first", "second"] * 2
    store.end()
    scrubber, counts = await second
    assert _masks_both(scrubber)
    assert counts == (2, 0)
    with pytest.raises(OSError):
        await first


@pytest.mark.anyio
async def test_two_builds_that_read_again_after_a_shared_failure_end_quietly(
    owner_build,
):
    """Two builds read the same keys again at once after the read they shared failed:
    each masks both keys, and forgetting those reads raises nothing in the loop."""
    from ge_api.services import job_logs

    unhandled: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: unhandled.append(context)
    )
    store = _HeldStore()
    first, *waited = [owner_build(store) for _ in range(3)]
    await _settle()
    store.end(OSError("down"))
    await _settle()
    assert len(store.reads) == 6
    store.end()
    done = await asyncio.gather(*waited)
    assert all(_masks_both(scrubber) for scrubber, _ in done)
    assert [counts for _, counts in done] == [(2, 0), (2, 0)]
    with pytest.raises(OSError):
        await first
    assert job_logs._SAVED_KEY_READS == {}
    assert unhandled == []


@pytest.mark.anyio
@pytest.mark.parametrize(("leaves", "counted"), [(0, (0, 2)), (1, (2, 0))])
async def test_a_visitor_who_leaves_does_not_end_a_read_others_wait_on(
    owner_build, leaves, counted
):
    """The build that started the reads, or the one waiting on them, is cancelled; the
    other still gets both keys from the same reads."""
    store = _HeldStore()
    builds = [owner_build(store), owner_build(store)]
    await _settle()
    builds[leaves].cancel()
    await _settle()
    assert len(store.reads) == 2
    store.end()
    scrubber, counts = await builds[1 - leaves]
    assert _masks_both(scrubber)
    assert counts == counted


@pytest.mark.anyio
@pytest.mark.parametrize("error", [None, OSError("down")])
async def test_reads_every_visitor_left_end_and_are_forgotten(owner_build, error):
    """With nobody waiting, a read ends in silence and leaves nothing behind."""
    from ge_api.services import job_logs

    unhandled: list[dict] = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: unhandled.append(context)
    )
    store = _HeldStore()
    builds = [owner_build(store), owner_build(store)]
    await _settle()
    assert len(job_logs._SAVED_KEY_READS) == 2
    for build in builds:
        build.cancel()
    await _settle()
    store.end(error)
    store.reads.clear()
    del builds, build
    await _settle()
    gc.collect()
    assert job_logs._SAVED_KEY_READS == {}
    assert unhandled == []


@pytest.mark.anyio
async def test_two_vaults_never_share_a_read(owner_build):
    """The same reference in another store is another secret."""
    stores = [_HeldStore(), _HeldStore()]
    builds = [owner_build(store) for store in stores]
    await _settle()
    assert [len(store.reads) for store in stores] == [2, 2]
    for store in stores:
        store.end()
    assert [counts for _, counts in await asyncio.gather(*builds)] == [(2, 0), (2, 0)]


@pytest.mark.anyio
async def test_a_runs_gateway_key_is_never_shared(owner_build):
    """A mint rewrites a gateway key at one reference, so each build reads its own."""
    store = _HeldStore()
    builds = [owner_build(store, "route") for _ in range(2)]
    await _settle()
    assert [ref for ref, _ in store.reads] == ["route", "route"]
    store.end()
    await _settle()
    store.end()
    done = await asyncio.gather(*builds)
    assert all(_opaque("route") not in scrub_(_opaque("route")) for scrub_, _ in done)
    assert [counts for _, counts in done] == [(3, 0), (1, 2)]


@pytest.mark.anyio
async def test_a_runs_gateway_keys_are_read_together():
    """Each gateway route key's read starts before any ends."""
    from ge_api.services import job_logs

    secrets = {ref: _opaque(ref) for ref in ("route", "judge")}
    started: list[str] = []
    all_started = asyncio.Event()

    async def together(ref: str) -> str:
        """Answer only once both reads have started."""
        started.append(ref)
        if len(started) == len(secrets):
            all_started.set()
        await all_started.wait()
        return secrets[ref]

    job_id = uuid4()
    job = SimpleNamespace(
        job_id=job_id,
        gateway_route=SimpleNamespace(
            job_id=job_id, secret_ref="route", judge_secret_ref="judge"
        ),
    )

    materials = await asyncio.wait_for(
        job_logs.gateway_redaction_materials(
            SimpleNamespace(execute=_empty_execute()),
            SimpleNamespace(get=together),
            job,
        ),
        0.5,
    )

    assert materials == [secrets["route"], secrets["judge"]]


@pytest.mark.anyio
@pytest.mark.parametrize("regrade", [False, True])
async def test_run_scrubber_releases_connection_before_vault_and_skips_unused_tables(
    monkeypatch, regrade
):
    """`before_io` runs before vault reads; unused side tables stay unloaded."""
    from ge_api.db.tables import JobSubmission, UserCredential
    from ge_api.services import credentials, job_log_redaction, job_logs

    job_id, source_id = uuid4(), uuid4()
    bound_id = uuid4()
    secrets = {
        "gw-main": _opaque("gw-main"),
        "gw-src": _opaque("gw-src"),
        "owner-1": _opaque("owner-1"),
        "bound-1": _opaque("bound-1"),
    }
    rows = {
        job_id: SimpleNamespace(
            job_id=job_id,
            submitted_by="owner",
            gateway_route=SimpleNamespace(job_id=job_id, secret_ref="gw-main"),
            log_redaction_by_pattern=True,
            credential_for=lambda role: bound_id,
            source_agent_job_id=source_id if regrade else None,
        ),
        source_id: SimpleNamespace(
            job_id=source_id,
            submitted_by="owner",
            gateway_route=SimpleNamespace(job_id=source_id, secret_ref="gw-src"),
            log_redaction_by_pattern=True,
            credential_for=lambda role: None,
            source_agent_job_id=None,
        ),
    }
    bound_cred = SimpleNamespace(
        credential_id=bound_id, user_id="owner", secret_ref="bound-1", revoked_at=None
    )
    owner_cred = SimpleNamespace(
        credential_id=uuid4(), user_id="owner", secret_ref="owner-1", revoked_at=None
    )
    events: list[str] = []
    seen_options: list[tuple] = []

    async def get(model, key, *, populate_existing=False, options=()):
        """Record job load options and serve the mocked job or bound credential."""
        events.append(f"db:{model.__name__}")
        if model is JobSubmission:
            seen_options.append(tuple(options))
            return rows[key]
        if model is UserCredential and key == bound_id:
            return bound_cred
        return None

    async def list_creds(session, *, user_id, include_revoked=False):
        """Record owner credential query and return one saved credential."""
        events.append("db:list_credentials")
        assert include_revoked is True
        return [owner_cred]

    async def load_refs(session, jid):
        """Record capture ref lookup and return no legacy capture rows."""
        events.append("db:capture_refs")
        return None

    async def before_io():
        """Record when the caller releases its DB connection."""
        events.append("close")

    async def vault(ref: str) -> str:
        """Record vault access and return the matching opaque secret."""
        events.append(f"vault:{ref}")
        return secrets[ref]

    monkeypatch.setattr(job_logs, "load_job_log_redaction_refs", load_refs)
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        job_log_redaction.read_job_log_redaction_materials,
    )
    monkeypatch.setattr(credentials, "list_credentials", list_creds)
    session = SimpleNamespace(get=get, execute=_empty_execute())
    store = SimpleNamespace(get=AsyncMock(side_effect=vault))

    built = await job_logs.build_run_scrubber_with_fingerprint(
        session, store, job_id, before_io=before_io
    )

    assert built is not None
    assert "close" in events
    close_idx = events.index("close")
    vault_idxs = [i for i, e in enumerate(events) if e.startswith("vault:")]
    assert vault_idxs and all(i > close_idx for i in vault_idxs)
    assert len(seen_options) == (2 if regrade else 1)
    for opts in seen_options:
        assert opts == job_logs.SCRUBBER_JOB_OPTIONS
    masked = built[0](
        f"{secrets['gw-main']} {secrets['owner-1']} {secrets['bound-1']}"
        + (f" {secrets['gw-src']}" if regrade else "")
    )
    assert secrets["gw-main"] not in masked
    assert secrets["owner-1"] not in masked
    assert secrets["bound-1"] not in masked
    if regrade:
        assert secrets["gw-src"] not in masked


@pytest.mark.anyio
async def test_legacy_capture_missing_falls_back_and_closes_again(monkeypatch):
    """A missing legacy capture falls back to saved keys and calls `before_io` again."""
    from ge_api.services import credentials, job_log_redaction, job_logs
    from ge_core.ports.secrets import SecretNotFound

    owner_secret = _opaque("legacy-owner")
    owner_cred = SimpleNamespace(
        credential_id=uuid4(), user_id="owner", secret_ref="owner-ref", revoked_at=None
    )
    job = SimpleNamespace(
        job_id=uuid4(),
        submitted_by="owner",
        gateway_route=None,
        log_redaction_by_pattern=False,
        credential_for=lambda role: None,
        source_agent_job_id=None,
    )
    events: list[str] = []

    async def load_refs(session, jid):
        """Return one legacy capture ref whose vault blob is gone."""
        events.append("db:capture_refs")
        return ["missing-cap"]

    async def list_creds(session, *, user_id, include_revoked=False):
        """Record the fallback credential lookup after the capture miss."""
        events.append("db:list_credentials")
        return [owner_cred]

    async def before_io():
        """Track each release of the DB connection before vault I/O."""
        events.append("close")

    async def vault(ref: str) -> str:
        """Fail the capture blob and serve the owner's live key."""
        events.append(f"vault:{ref}")
        if ref == "missing-cap":
            raise SecretNotFound(ref)
        return owner_secret

    monkeypatch.setattr(job_logs, "load_job_log_redaction_refs", load_refs)
    monkeypatch.setattr(
        job_logs,
        "read_job_log_redaction_materials",
        job_log_redaction.read_job_log_redaction_materials,
    )
    monkeypatch.setattr(credentials, "list_credentials", list_creds)
    session = SimpleNamespace(get=AsyncMock(return_value=job), execute=_empty_execute())

    built = await job_logs.build_run_scrubber_with_fingerprint(
        session, SimpleNamespace(get=vault), job.job_id, before_io=before_io
    )

    assert built is not None
    assert owner_secret not in built[0](f"leaked {owner_secret}")
    assert events.index("close") < events.index("vault:missing-cap")
    assert events.index("db:list_credentials") < events.index("vault:owner-ref")
    closes_after_fallback = [
        i
        for i, e in enumerate(events)
        if e == "close"
        and events.index("db:list_credentials") < i < events.index("vault:owner-ref")
    ]
    assert closes_after_fallback


@pytest.mark.anyio
async def test_load_job_log_redaction_refs_uses_one_query_and_enforces_checks():
    """One query validates revoked, invalidated, and >128 capture contexts."""
    from ge_api.services import job_log_redaction as jlr
    from ge_core.ports.secrets import SecretNotFound

    def _session(rows):
        """Return a session stub yielding *rows* and counting execute calls."""
        return SimpleNamespace(
            execute=AsyncMock(return_value=rows),
        )

    s_empty = _session([])
    assert await jlr.load_job_log_redaction_refs(s_empty, uuid4()) is None
    assert s_empty.execute.await_count == 1

    s_ok = _session([("ref-1", None, False), ("ref-2", None, False)])
    assert await jlr.load_job_log_redaction_refs(s_ok, uuid4()) == ["ref-1", "ref-2"]
    assert s_ok.execute.await_count == 1

    with pytest.raises(jlr.JobLogRedactionUncertified):
        await jlr.load_job_log_redaction_refs(
            _session([("ref-1", None, True)]), uuid4()
        )
    with pytest.raises(jlr.JobLogRedactionUncertified):
        await jlr.load_job_log_redaction_refs(
            _session([("ref-1", "2026-01-01", False)]), uuid4()
        )
    with pytest.raises(jlr.JobLogRedactionUncertified):
        await jlr.load_job_log_redaction_refs(
            _session([(f"ref-{i}", None, False) for i in range(jlr.MAX_CONTEXTS + 1)]),
            uuid4(),
        )
    with pytest.raises(jlr.JobLogRedactionMissing):
        await jlr.read_job_log_redaction_materials(
            SimpleNamespace(get=AsyncMock(side_effect=SecretNotFound("ref-1"))),
            ["ref-1"],
        )


@pytest.mark.anyio
async def test_replaced_secret_recloses_connection_before_replacement_vault_read(
    monkeypatch,
):
    """A SecretNotFound replacement lookup re-runs `before_io` before vault I/O."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import credentials, job_logs
    from ge_core.ports.secrets import SecretNotFound

    job_id = uuid4()
    new_secret = _opaque("replaced")
    old_cred = SimpleNamespace(
        credential_id=uuid4(), user_id="owner", secret_ref="old-ref", revoked_at=None
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
        source_agent_job_id=None,
    )
    events: list[str] = []

    async def get(model, key, *, populate_existing=False, options=()):
        """Serve the mocked job row."""
        return job if model is JobSubmission else None

    async def scalar(_query):
        """Record the replacement-ref DB query and return the new ref."""
        events.append("db:replace")
        return "new-ref"

    async def list_creds(_session, *, user_id, include_revoked=False):
        """Return one saved credential pointing to the old deleted ref."""
        events.append("db:list_credentials")
        return [old_cred]

    async def before_io():
        """Record each release of the DB connection."""
        events.append("close")

    async def vault(ref: str) -> str:
        """Miss on the old ref and return the replacement secret."""
        events.append(f"vault:{ref}")
        if ref == "old-ref":
            raise SecretNotFound(ref)
        return new_secret

    monkeypatch.setattr(credentials, "list_credentials", list_creds)
    session = SimpleNamespace(get=get, scalar=scalar, execute=_empty_execute())

    built = await job_logs.build_run_scrubber_with_fingerprint(
        session, SimpleNamespace(get=vault), job_id, before_io=before_io
    )

    assert built is not None
    assert new_secret not in built[0](f"leaked {new_secret}")
    replace_idx = events.index("db:replace")
    new_vault_idx = events.index("vault:new-ref")
    assert any(
        e == "close" and replace_idx < i < new_vault_idx for i, e in enumerate(events)
    ), events


@pytest.mark.anyio
async def test_missing_source_replaced_secret_recloses_before_replacement_vault_read(
    monkeypatch,
):
    """Missing-source fallback re-runs `before_io` after `_replacing_secret` queries."""
    from ge_api.db.tables import JobSubmission
    from ge_api.services import credentials, job_logs
    from ge_core.ports.secrets import SecretNotFound

    job_id, source_id = uuid4(), uuid4()
    new_secret = _opaque("missing-src-replaced")
    old_cred = SimpleNamespace(
        credential_id=uuid4(), user_id="owner", secret_ref="old-ref", revoked_at=None
    )
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        gateway_route=None,
        log_redaction_by_pattern=True,
        credential_for=lambda role: None,
        source_agent_job_id=source_id,
    )
    events: list[str] = []

    async def get(model, key, *, populate_existing=False, options=()):
        """Serve the regrade job and report its source job missing."""
        if model is JobSubmission and key == job_id:
            return job
        return None

    async def scalar(_query):
        """Record the replacement lookup and return the new ref."""
        events.append("db:replace")
        return "new-ref"

    async def list_creds(_session, *, user_id, include_revoked=False):
        """Return one stale saved credential for the owner."""
        return [old_cred]

    async def before_io():
        """Record each release of the DB connection."""
        events.append("close")

    async def vault(ref: str) -> str:
        """Miss on the old ref and serve the replacement secret."""
        events.append(f"vault:{ref}")
        if ref == "old-ref":
            raise SecretNotFound(ref)
        return new_secret

    monkeypatch.setattr(credentials, "list_credentials", list_creds)
    session = SimpleNamespace(get=get, scalar=scalar, execute=_empty_execute())

    built = await job_logs.build_run_scrubber_with_fingerprint(
        session, SimpleNamespace(get=vault), job_id, before_io=before_io
    )

    assert built is not None
    assert new_secret not in built[0](f"leaked {new_secret}")
    replace_idx = events.index("db:replace")
    new_vault_idx = events.index("vault:new-ref")
    assert any(
        e == "close" and replace_idx < i < new_vault_idx for i, e in enumerate(events)
    ), events
