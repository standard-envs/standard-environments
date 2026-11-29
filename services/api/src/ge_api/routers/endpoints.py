"""Self-hosted endpoints over HTTP: caller-scoped like the vault, no route
returns a secret, the connector config comes back once (ticket 144)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, status

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.deps import CoreServices, CurrentUser, DbSession
from ge_api.schemas import (
    ConnectorDownload,
    ConnectorRead,
    EndpointCreate,
    EndpointCreated,
    EndpointModelDeclare,
    EndpointModelRead,
    EndpointModelSamplingSet,
    EndpointRead,
    EndpointUpdate,
    SamplingFieldRead,
)
from ge_api.services.endpoints import (
    EditSuperseded,
    EndpointForbidden,
    EndpointNotFound,
    EndpointRefused,
    certify_endpoint_judge,
    create_endpoint,
    declare_model_quantization,
    destroy_endpoint_secrets,
    detach_stale_deployments,
    edit_still_current,
    effective_status,
    gguf_format,
    list_endpoints,
    read_endpoint,
    refresh_endpoint,
    revoke_endpoint,
    routing_snapshot,
    set_model_sampling,
    update_endpoint,
)
from ge_api.services.studio_control import evict_job, load_options_for
from ge_core.models.sampling import SAMPLING_FIELDS
from ge_core.relay.connector_config import run_commands
from ge_core.relay.release import pinned_frp_release

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/settings/endpoints", tags=["settings"])


def _sampling_fields(model: EndpointModel) -> list[SamplingFieldRead]:
    """The registry rows the web renders this model's fields from; a choice field
    is listed only with the values the model's server offers."""
    return [
        SamplingFieldRead(
            name=field.name,
            label=field.label,
            description=field.description,
            kind=field.kind,
            minimum=field.minimum,
            maximum=field.maximum,
            exclusive_minimum=field.exclusive_minimum,
            protocols=[protocol.value for protocol in field.protocols],
            choices=list(model.reasoning_choices) if field.kind == "choice" else [],
        )
        for field in SAMPLING_FIELDS
        if field.kind != "choice" or model.reasoning_choices
    ]


def _model_read(model: EndpointModel, endpoint: ModelEndpoint) -> EndpointModelRead:
    """One model as the endpoint read shows it."""
    options = load_options_for(endpoint, model)
    return EndpointModelRead(
        model_id=model.model_id,
        display_name=model.display_name,
        gateway_alias=model.gateway_alias,
        harbor_model_name=f"openai/{model.gateway_alias}",
        supports_tools=model.supports_tools,
        supports_vision=model.supports_vision,
        supports_reasoning=model.supports_reasoning,
        reasoning_efforts=model.reasoning_efforts,
        default_reasoning_effort=model.default_reasoning_effort,
        context_length=model.context_length,
        loaded=model.loaded,
        model_format=model.model_format,
        quantization=model.effective_quantization,
        declared_quantization=model.declared_quantization,
        quantization_source=(
            "probed"
            if model.quantization
            else "declared"
            if model.declared_quantization and not model.quantization_unrecognized
            else None
        ),
        quantization_unrecognized=(
            model.quantization_unrecognized and gguf_format(model) is not False
        ),
        training_context_length=model.training_context_length,
        parameter_count=model.parameter_count,
        size_bytes=model.size_bytes,
        parallel_slots=model.parallel_slots,
        speculative_decoding=model.speculative_decoding,
        server_build=model.server_build,
        judge_certified=model.judge_certified_at is not None,
        judge_certified_at=model.judge_certified_at,
        judge_certification_reason=model.judge_certification_reason,
        seen_at=model.seen_at,
        disappeared_at=model.disappeared_at,
        load_options=options,
        sampling=model.run_sampling,
        sampling_fields=_sampling_fields(model),
    )


def _read(endpoint: ModelEndpoint) -> EndpointRead:
    return EndpointRead(
        endpoint_id=endpoint.endpoint_id,
        label=endpoint.label,
        access=endpoint.access,
        server_kind=endpoint.server_kind,
        public_url=endpoint.public_url,
        relay_port=endpoint.slot.port if endpoint.slot is not None else None,
        has_upstream_key=endpoint.upstream_key_secret_ref is not None,
        anthropic_dialect=endpoint.anthropic_dialect,
        status=effective_status(endpoint, datetime.now(UTC)),
        created_at=endpoint.created_at,
        last_seen_at=endpoint.last_seen_at,
        last_probe_at=endpoint.last_probe_at,
        revoked_at=endpoint.revoked_at,
        probe_reason=endpoint.probe_reason,
        models=[
            _model_read(model, endpoint)
            for model in sorted(endpoint.models, key=lambda item: item.model_id)
            if model.disappeared_at is None
        ],
    )


async def _persist_partial(session) -> None:
    """Gateway calls already happened; the rows must say so despite the 409."""
    await session.commit()


async def _commit(session) -> None:
    """Commit here so secret material and rows change hands together."""
    await session.commit()


async def _destroy_material(session, store, endpoint: ModelEndpoint) -> None:
    """After the revoked row committed, destroy its secrets and clear the refs.
    A failed delete keeps the ref on the row as the pending-cleanup marker."""
    try:
        await destroy_endpoint_secrets(store, endpoint)
    except Exception:
        logger.exception(
            "endpoint %s revoked; secret cleanup pending (refs kept for the sweep)",
            endpoint.endpoint_id,
        )
        return
    await _commit(session)


async def _destroy_refs(session, store, refs: list[str]) -> None:
    """After the edited row committed, destroy a replaced secret ref.
    A failed delete just orphans it in the store; nothing points at it."""
    for ref in refs:
        try:
            await store.delete(ref)
        except Exception:
            logger.exception(
                "endpoint token replace: secret cleanup pending for %s", ref
            )


async def _owned(session, endpoint_id: UUID, user_id: str) -> ModelEndpoint:
    try:
        return await read_endpoint(session, endpoint_id=endpoint_id, user_id=user_id)
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "endpoint not found") from exc
    except EndpointForbidden as exc:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "that endpoint belongs to another user"
        ) from exc


@router.post(
    "",
    response_model=EndpointCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Register a self-hosted model server",
)
async def create_user_endpoint(
    body: EndpointCreate,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
) -> EndpointCreated:
    try:
        endpoint, bundle = await create_endpoint(
            session,
            services.secrets,
            services.settings,
            proxy=services.litellm_proxy,
            user_id=principal.user_id,
            label=body.label,
            access=body.access,
            local_port=body.local_port,
            public_url=body.public_url,
            upstream_api_key=body.upstream_api_key,
        )
    except EndpointRefused as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    connector = None
    if bundle is not None:
        release = pinned_frp_release()
        connector = ConnectorRead(
            frpc_toml=bundle.frpc_toml,
            run_commands=dict(run_commands()),
            relay_host=bundle.relay_host,
            relay_port=bundle.relay_port,
            assigned_port=bundle.assigned_port,
            ca_pem=bundle.ca_pem,
            ca_file_name=bundle.ca_file_name,
            frp_version=release.version,
            downloads=[
                ConnectorDownload(
                    platform=asset.platform,
                    url=asset.url,
                    sha256=asset.sha256,
                    binary=release.binary_name(asset.platform),
                )
                for asset in release.assets.values()
            ],
        )
    created = EndpointCreated(endpoint=_read(endpoint), connector=connector)
    try:
        await _commit(session)
    except BaseException:
        # The commit outcome is unknown here (the server may have committed),
        # so the material is kept; an orphan is swept, a live row is not broken.
        logger.exception(
            "endpoint %s create commit failed; secret refs %s kept for the sweep",
            endpoint.endpoint_id,
            [endpoint.connector_secret_ref, endpoint.upstream_key_secret_ref],
        )
        raise
    return created


@router.get("", response_model=list[EndpointRead], summary="List your endpoints")
async def list_user_endpoints(
    principal: CurrentUser,
    session: DbSession,
    include_revoked: bool = Query(False),
) -> list[EndpointRead]:
    rows = await list_endpoints(
        session, user_id=principal.user_id, include_revoked=include_revoked
    )
    return [_read(row) for row in rows]


@router.get("/{endpoint_id}", response_model=EndpointRead, summary="One endpoint")
async def read_user_endpoint(
    endpoint_id: UUID, principal: CurrentUser, session: DbSession
) -> EndpointRead:
    return _read(await _owned(session, endpoint_id, principal.user_id))


@router.patch("/{endpoint_id}", response_model=EndpointRead, summary="Edit an endpoint")
async def update_user_endpoint(
    endpoint_id: UUID,
    body: EndpointUpdate,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> EndpointRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    fields = body.model_fields_set
    clear_token = "upstream_api_key" in fields and body.upstream_api_key is None
    try:
        endpoint, old_ref, routing_changed = await update_endpoint(
            session,
            services.secrets,
            services.settings,
            proxy=services.litellm_proxy,
            endpoint=endpoint,
            label=body.label if "label" in fields else None,
            public_url=body.public_url if "public_url" in fields else None,
            upstream_api_key=(
                body.upstream_api_key
                if "upstream_api_key" in fields and not clear_token
                else None
            ),
            clear_upstream_api_key=clear_token,
        )
    except EndpointRefused as exc:
        # Nothing was mutated before this refusal (validated first), so the
        # only correct move is to drop the transaction, not partial-commit it.
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    await _commit(session)
    if old_ref is not None:
        await _destroy_refs(session, services.secrets, [old_ref])
    if not routing_changed:
        # A metadata-only edit never probes, dated catalog or not.
        return _read(endpoint)
    installed = routing_snapshot(endpoint)
    try:
        refreshed, result = await refresh_endpoint(
            session,
            services.secrets,
            services.settings,
            services.litellm_proxy,
            endpoint,
            transport=getattr(request.app.state, "endpoint_transport", None),
            resolver=getattr(request.app.state, "endpoint_resolver", None),
            expected_routing=installed,
        )
    except EditSuperseded:
        # A newer edit owns the routing now; it probed and cleans up itself.
        await _persist_partial(session)
        return _read(endpoint)
    except EndpointRefused:
        # The gateway refused the re-registration of the rows now hidden; their
        # deployments still point at the pre-edit api_base/api_key.
        if await edit_still_current(session, endpoint, installed):
            await detach_stale_deployments(
                session, services.litellm_proxy, endpoint, hidden_only=True
            )
        await _persist_partial(session)
        return _read(endpoint)
    if not result.ok and await edit_still_current(session, refreshed, installed):
        # The new api_base/api_key never proved out; the old deployments
        # must not keep serving traffic under them. A newer edit owns its own.
        await detach_stale_deployments(session, services.litellm_proxy, refreshed)
    return _read(refreshed)


@router.delete(
    "/{endpoint_id}", response_model=EndpointRead, summary="Revoke an endpoint"
)
async def revoke_user_endpoint(
    endpoint_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> EndpointRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        revoked = await revoke_endpoint(
            session, services.secrets, services.litellm_proxy, endpoint
        )
    except EndpointRefused as exc:
        await _persist_partial(session)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    body = _read(revoked)
    studio_loads = getattr(request.app.state, "studio_loads", None)
    await evict_job(
        session, studio_loads if studio_loads is not None else {}, endpoint_id
    )
    await _commit(session)
    await _destroy_material(session, services.secrets, revoked)
    return body


@router.post(
    "/{endpoint_id}/refresh",
    response_model=EndpointRead,
    summary="Probe the server and refresh its model list",
)
async def refresh_user_endpoint(
    endpoint_id: UUID,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> EndpointRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        refreshed, result = await refresh_endpoint(
            session,
            services.secrets,
            services.settings,
            services.litellm_proxy,
            endpoint,
            transport=getattr(request.app.state, "endpoint_transport", None),
            resolver=getattr(request.app.state, "endpoint_resolver", None),
        )
    except EndpointRefused as exc:
        await _persist_partial(session)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _read(refreshed)


@router.patch(
    "/{endpoint_id}/models/{gateway_alias}",
    response_model=EndpointModelRead,
    summary="Declare a model's quantization: the override after a rejected report",
)
async def declare_user_endpoint_model(
    endpoint_id: UUID,
    gateway_alias: str,
    body: EndpointModelDeclare,
    principal: CurrentUser,
    session: DbSession,
) -> EndpointModelRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        row = await declare_model_quantization(
            session,
            endpoint,
            gateway_alias=gateway_alias,
            value=body.declared_quantization,
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    read = _model_read(row, endpoint)
    await _commit(session)
    return read


@router.put(
    "/{endpoint_id}/models/{gateway_alias}/sampling",
    response_model=EndpointModelRead,
    summary="Set the sampling a model's runs use when a request carries none",
)
async def set_user_endpoint_model_sampling(
    endpoint_id: UUID,
    gateway_alias: str,
    body: EndpointModelSamplingSet,
    request: Request,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
) -> EndpointModelRead:
    """Store the sampling and re-register the deployment with it."""
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        row = await set_model_sampling(
            session,
            services.secrets,
            services.settings,
            services.litellm_proxy,
            endpoint,
            gateway_alias=gateway_alias,
            sampling=body.values(),
            resolver=getattr(request.app.state, "endpoint_resolver", None),
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        await _persist_partial(session)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    read = _model_read(row, endpoint)
    await _commit(session)
    return read


@router.post(
    "/{endpoint_id}/models/{gateway_alias}/certify-judge",
    response_model=EndpointModelRead,
    summary="Certify one model as an LLM judge through the gateway",
)
async def certify_user_endpoint_judge(
    endpoint_id: UUID,
    gateway_alias: str,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    request: Request,
) -> EndpointModelRead:
    endpoint = await _owned(session, endpoint_id, principal.user_id)
    try:
        row, _ = await certify_endpoint_judge(
            session,
            services.litellm_proxy,
            endpoint,
            gateway_alias_value=gateway_alias,
            transport=getattr(request.app.state, "judge_transport", None),
        )
    except EndpointNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "model not found") from exc
    except EndpointRefused as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return _model_read(row, endpoint)
