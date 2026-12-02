"""The allowlisted endpoint and model wire forms shared by REST and display rows."""

from datetime import UTC, datetime

from ge_api.db.tables import EndpointModel, ModelEndpoint
from ge_api.schemas import EndpointModelRead, EndpointRead, SamplingFieldRead
from ge_api.services.endpoints import effective_status
from ge_api.services.studio_control import load_options_for
from ge_core.models.sampling import SAMPLING_FIELDS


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


def endpoint_model_read(
    model: EndpointModel, endpoint: ModelEndpoint
) -> EndpointModelRead:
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
        quantization_unrecognized=model.build_refused,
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


def endpoint_read(endpoint: ModelEndpoint) -> EndpointRead:
    """Serialize the safe endpoint wire answer shared by REST and Zero."""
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
            endpoint_model_read(model, endpoint)
            for model in sorted(endpoint.models, key=lambda item: item.model_id)
            if model.disappeared_at is None
        ],
    )
