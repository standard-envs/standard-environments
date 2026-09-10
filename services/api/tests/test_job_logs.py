"""Job diagnostics remain readable without creating synthetic trials."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from ge_api.deps import get_current_user, get_services, get_session
from ge_api.routers.jobs import router
from ge_api.services.job_logs import MAX_LOG_BYTES, local_log, retained_log
from ge_core.adapters.local_storage import LocalFileStorage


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
async def test_manifest_digest_mismatch_is_refused():
    storage = SimpleNamespace(get_prefix=AsyncMock(return_value=b"{}"))
    with pytest.raises(ValueError, match="invalid output manifest"):
        await retained_log(storage, "sha256:" + "0" * 64, "agent")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "admin,owner,status", [(False, False, 404), (False, True, 200), (True, False, 200)]
)
async def test_log_route_owner_or_admin_without_trials(tmp_path, admin, owner, status):
    job_id = uuid4()
    root = tmp_path / "run"
    (root / "jobs" / str(job_id)).mkdir(parents=True)
    (root / "harbor.log").write_text("AGY_MODEL_EFFORT is missing")
    job = SimpleNamespace(
        job_id=job_id,
        submitted_by="owner",
        environment="docker",
        output_dir=str(root / "jobs" / str(job_id)),
    )
    session = SimpleNamespace(
        get=AsyncMock(return_value=job), scalars=AsyncMock(return_value=[])
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner" if owner else "other", is_admin=admin
    )
    app.dependency_overrides[get_session] = lambda: session
    app.dependency_overrides[get_services] = lambda: SimpleNamespace(settings=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://test"
    ) as client:
        response = await client.get(f"/jobs/{job_id}/logs")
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
