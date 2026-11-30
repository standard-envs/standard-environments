"""A server kind change and the judge certificate, through the endpoints API."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from uuid import UUID

import httpx
import sqlalchemy as sa
from test_endpoints_api import (  # noqa: F401  (relay_services is an autouse fixture)
    QWEN,
    RECORDED_STUDIO_MODELS,
    _public_endpoint,
    _refresh_models,
    _studio_server,
    relay_services,
)

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.testing import as_user
from ge_core.models.self_hosted import ServerKind


async def test_a_new_server_kind_ends_the_judge_certificate(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """Another kind of server is another server, so the old certificate ends even when
    it serves the same facts, states no build and the declaration keeps the build."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    studio = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    studio["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(studio)
    await _refresh_models(client, endpoint_id, headers)
    # The row now holds exactly what Studio serves; only the confirmed kind differs.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(
            server_kind=ServerKind.LLAMACPP, confirmed_server_kind=ServerKind.LLAMACPP
        )
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(declared_quantization="Q8_0", judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert row.effective_quantization == "Q8_0"
    assert row.judge_certified_at is None


async def test_a_first_identified_kind_drops_facts_kept_before_kinds_were_confirmed(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """A generic row the migration marked unvouched may hold another server's build, so
    the first identification drops it and its certificate; the declaration stands."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    await _refresh_models(client, endpoint_id, headers)
    # The state the unvouched-kind migration leaves on a legacy generic row.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(
            server_kind=ServerKind.OPENAI_COMPATIBLE,
            confirmed_server_kind=ServerKind.OPENAI_COMPATIBLE,
        )
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(declared_quantization="Q8_0", judge_certified_at=datetime.now(UTC))
    )
    await session.commit()
    studio = json.loads(json.dumps(RECORDED_STUDIO_MODELS))
    studio["data"] = [{"id": QWEN}]
    api_app.state.endpoint_transport = _studio_server(studio)

    await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert (row.quantization, row.effective_quantization) == (None, "Q8_0")
    assert row.judge_certified_at is None


async def test_an_endpoint_only_read_as_generic_keeps_its_certificate_when_identified(
    client: httpx.AsyncClient, users: dict[str, str], api_app, session
) -> None:
    """llama.cpp read as generic while /props was down is the same server once
    identified, so its first identification keeps the certificate and the build."""
    headers = as_user(users["contributor"])
    endpoint_id = await _public_endpoint(client, users, api_app)
    stated = (await _refresh_models(client, endpoint_id, headers))[QWEN]
    # Every read so far was generic, so no kind was ever confirmed.
    await session.execute(
        sa.update(ModelEndpoint)
        .where(ModelEndpoint.endpoint_id == UUID(endpoint_id))
        .values(server_kind=ServerKind.OPENAI_COMPATIBLE, confirmed_server_kind=None)
    )
    await session.execute(
        sa.update(EndpointModel)
        .where(EndpointModel.model_id == QWEN)
        .values(judge_certified_at=datetime.now(UTC))
    )
    await session.commit()

    models = await _refresh_models(client, endpoint_id, headers)

    session.expire_all()
    row = await session.scalar(
        sa.select(EndpointModel).where(EndpointModel.model_id == QWEN)
    )
    assert models[QWEN]["quantization"] == stated["quantization"]
    assert row.judge_certified_at is not None
