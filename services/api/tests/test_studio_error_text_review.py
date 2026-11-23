"""A decoded Studio error must finish its load rather than strand its lease."""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import suppress
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import selectinload

from ge_api.db.tables import EndpointModel, ModelEndpoint, User
from ge_api.services import studio_control as control
from ge_api.services.worker_wakes import worker_wakes
from ge_core.adapters.local_secrets import LocalFileSecretStore
from ge_core.adapters.self_hosted_probe import HttpResponse
from ge_core.adapters.studio_control import StudioLoadOptions
from ge_core.config import Settings
from ge_core.models.self_hosted import EndpointAccess, EndpointStatus, ServerKind
from ge_core.ports.identity import Role

_SECRET = "sk-studio-error-review-" + "aB2cD3eF4" * 5
_MODEL = "test/error-text-model"


class _ErrorStudio:
    """Return valid JSON that decodes to an error with a database-invalid character."""

    def __init__(self, bad_character: str) -> None:
        """Keep the first error malformed and record accepted load requests."""
        self.bad_character = bad_character
        self.loads: list[dict] = []

    async def request(self, method: str, url: str, **kwargs) -> HttpResponse:
        """Echo the real endpoint secret beside the decoded control or surrogate."""
        assert any(_SECRET in value for value in kwargs["headers"].values())
        if method == "POST" and url.endswith("/v1/load"):
            self.loads.append(dict(kwargs["json_body"]))
            message = (
                f"Studio rejected request: {self.bad_character}{_SECRET}"
                f"{self.bad_character}; GPU memory exhausted"
            )
            return HttpResponse(
                500,
                json.dumps({"error": {"message": message}}, ensure_ascii=True).encode(),
            )
        if method == "GET" and url.endswith("/v1/load-progress"):
            return HttpResponse(200, b'{"phase": null}')
        if method == "GET" and url.endswith("/v1/status"):
            return HttpResponse(
                200,
                b'{"active_model": null, "model_identifier": null, "loaded": []}',
            )
        return HttpResponse(404, b"{}")


class _PublicResolver:
    """Use a public fixture address without external DNS."""

    async def resolve(self, host: str) -> tuple[str, ...]:
        """Return an address accepted by production destination validation."""
        del host
        return ("1.1.1.1",)


async def _endpoint(session, endpoint_id):
    """Read endpoint relationships through the same independent session as a route."""
    endpoint = await session.scalar(
        sa.select(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == endpoint_id)
        .options(selectinload(ModelEndpoint.models), selectinload(ModelEndpoint.slot))
    )
    assert endpoint is not None
    return endpoint


async def _start(factory, endpoint_id, alias, store, settings, server, jobs):
    """Reserve and commit a real load, adapting only its process-local task wrapper."""
    async with factory() as writer:
        started = await control.begin_load(
            writer,
            store,
            settings,
            _PublicResolver(),
            server,
            None,
            await _endpoint(writer, endpoint_id),
            alias,
            StudioLoadOptions(context_length=4096, lanes=1),
            jobs=jobs,
            sessionmaker=factory,
            remember=False,
        )
        await writer.commit()
        tracked = jobs[endpoint_id]
        task = tracked if isinstance(tracked, asyncio.Task) else tracked.task
        assert isinstance(task, asyncio.Task)
        return started, task


@pytest.mark.parametrize("bad_character", ["\x00", "\ud800"], ids=["NUL", "surrogate"])
async def test_a_decoded_invalid_error_finishes_and_allows_an_immediate_new_load(
    isolated_engine, tmp_path, bad_character
) -> None:
    """A scrubbed failure releases its lease and permits a new request."""
    factory = async_sessionmaker(
        isolated_engine, expire_on_commit=False, autoflush=False
    )
    store = LocalFileSecretStore(tmp_path / "secrets")
    secret_ref = await store.put(_SECRET)
    endpoint_id = uuid4()
    alias = f"sh-{endpoint_id.hex[:8]}-error-model"
    owner = f"studio-error-owner-{uuid4().hex}"
    async with factory() as seed:
        seed.add(User(user_id=owner, role=Role.CONTRIBUTOR))
        await seed.flush()
        seed.add(
            ModelEndpoint(
                endpoint_id=endpoint_id,
                user_id=owner,
                label="Studio error text",
                access=EndpointAccess.PUBLIC_URL,
                public_url="https://studio.example.com",
                upstream_key_secret_ref=secret_ref,
                status=EndpointStatus.CONNECTED,
                server_kind=ServerKind.UNSLOTH_STUDIO,
            )
        )
        await seed.flush()
        seed.add(
            EndpointModel(
                endpoint_id=endpoint_id,
                model_id=_MODEL,
                display_name="Error text model",
                gateway_alias=alias,
                loaded=False,
                seen_at=datetime.now(UTC),
            )
        )
        await seed.commit()
    settings = Settings(_env_file=None)
    server, jobs = _ErrorStudio(bad_character), {}
    tasks: set[asyncio.Task] = set()
    worker_wakes.resync()
    try:
        first, task = await _start(
            factory, endpoint_id, alias, store, settings, server, jobs
        )
        tasks.add(task)
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), timeout=3)
        async with factory() as reader:
            endpoint = await _endpoint(reader, endpoint_id)
            assert endpoint.studio_load_expires_at is None, (
                "the decoded error stranded the lease instead of persisting failure; "
                f"task_finished={task.done()}"
            )
            assert task.done()
            compatibility = (
                {"jobs": jobs}
                if "jobs" in inspect.signature(control.progress).parameters
                else {}
            )
            view = await control.progress(
                reader,
                store,
                settings,
                _PublicResolver(),
                server,
                endpoint,
                alias,
                **compatibility,
            )
            assert view.state == "failed"
            assert view.job is not None
            assert view.job.load_request_id == first.load_request_id
            error = view.job.error or ""
            assert "Studio rejected request:" in error
            assert "GPU memory exhausted" in error
            assert _SECRET not in error
        server.bad_character = ""

        second, retry_task = await _start(
            factory, endpoint_id, alias, store, settings, server, jobs
        )

        tasks.add(retry_task)
        assert second.load_request_id != first.load_request_id
        await asyncio.wait_for(retry_task, timeout=3)
        assert len(server.loads) == 2
        assert server.loads[0]["load_request_id"] == first.load_request_id
        assert server.loads[1]["load_request_id"] == second.load_request_id
        async with factory() as reader:
            endpoint = await reader.get(ModelEndpoint, endpoint_id)
            assert endpoint is not None and endpoint.studio_load_expires_at is None
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        worker_wakes.disconnect()
