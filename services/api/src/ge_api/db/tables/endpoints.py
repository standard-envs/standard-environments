"""Category B -- self-hosted endpoints, relay slots, endpoint models; no
column holds a secret, and revocation is a timestamp (ticket 144)."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_api.db.load_setting_columns import read_load_settings, write_load_settings
from ge_api.db.sampling_columns import read_sampling, write_sampling
from ge_cli_core.models.model_shapes import SELF_HOSTED_ALIAS_PATTERN
from ge_core.models.load_settings import LoadSettingValues
from ge_core.models.quantization import rejection_state, stated_quantization
from ge_core.models.sampling import (
    SamplingValues,
    effective_sampling,
    reasoning_choices,
)
from ge_core.models.self_hosted import (
    MODEL_ID_MAX_BYTES,
    EndpointAccess,
    EndpointStatus,
    ServerKind,
)

if TYPE_CHECKING:
    from ge_core.adapters.studio_control import StudioStatus


def _effective_quantization(
    observed: str | None, declared: str | None, unrecognized: bool = False
) -> str | None:
    """Prefer the observed build, falling back to the owner's declaration, which
    never stands in for a build the server stated and the vocabulary rejected."""
    return None if unrecognized else observed or declared


# Formats a probe or model id can name that are never GGUF builds.
NON_GGUF_FORMATS = ("mlx", "safetensors")


def gguf_format(model: EndpointModel) -> bool | None:
    """The probed format decides; the model id is only a hint when it is absent.
    True for GGUF, False for a known other format, None when nothing says."""
    fmt = (model.model_format or "").casefold()
    if fmt == "gguf":
        return True
    if fmt in NON_GGUF_FORMATS:
        return False
    name = model.model_id.casefold()
    if "gguf" in name:
        return True
    if any(hint in name for hint in NON_GGUF_FORMATS):
        return False
    return None


class ModelEndpoint(Base):
    """One self-hosted server belonging to one user."""

    __tablename__ = "model_endpoints"
    __table_args__ = (
        sa.CheckConstraint("length(label) > 0", name="label_not_empty"),
        sa.CheckConstraint(
            "(access = 'relay' AND public_url IS NULL "
            "AND (connector_secret_ref IS NOT NULL OR revoked_at IS NOT NULL)) OR "
            "(access = 'public_url' AND public_url IS NOT NULL "
            "AND connector_secret_ref IS NULL)",
            name="access_shape",
        ),
        sa.CheckConstraint(
            "public_url IS NULL OR public_url LIKE 'https://%'",
            name="public_url_https",
        ),
        sa.CheckConstraint(
            "(status = 'revoked') = (revoked_at IS NOT NULL)", name="revoked_shape"
        ),
        sa.Index(
            "ix_model_endpoints_live",
            "user_id",
            postgresql_where=sa.text("revoked_at IS NULL"),
        ),
    )

    endpoint_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label: Mapped[str] = mapped_column(sa.Text, nullable=False)
    access: Mapped[EndpointAccess] = mapped_column(
        pg_enum(EndpointAccess, "endpoint_access"), nullable=False
    )
    #: Detected by the probe; NULL until the first successful probe.
    server_kind: Mapped[ServerKind | None] = mapped_column(
        pg_enum(ServerKind, "server_kind")
    )
    #: The last kind a detector positively identified; `openai_compatible` only on a row
    #: stored as generic before kinds were confirmed, its facts vouched for by none.
    confirmed_server_kind: Mapped[ServerKind | None] = mapped_column(
        pg_enum(ServerKind, "server_kind")
    )
    public_url: Mapped[str | None] = mapped_column(sa.Text)
    connector_secret_ref: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    upstream_key_secret_ref: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    #: ``/v1/messages`` answered the dialect probe.
    anthropic_dialect: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false(), default=False
    )
    status: Mapped[EndpointStatus] = mapped_column(
        pg_enum(EndpointStatus, "endpoint_status"),
        nullable=False,
        default=EndpointStatus.PENDING,
    )
    created_at: Mapped[datetime] = created_at()
    studio_load_expires_at: Mapped[datetime | None] = mapped_column(Timestamp)
    last_seen_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When reconcile disconnected a bound relay without a CloseProxy.
    relay_lapsed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: frp run id of the connector holding the proxy; a replaced one is ignored.
    relay_run_id: Mapped[str | None] = mapped_column(sa.Text)
    last_probe_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When the catalog was last probed (failed or not) or voided by a relay reconnect;
    #: a prior probe older than this yields.
    probed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Why the last probe failed; null after a success.
    probe_reason: Mapped[str | None] = mapped_column(sa.Text)
    #: When a read's background re-probe last claimed this endpoint; every process
    #: honours it for REPROBE_BACKOFF.
    probe_requested_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When the worker last attempted this Studio lane's live status read.
    studio_lane_refreshed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: API changes to loaded facts invalidate a worker's earlier Studio observation.
    studio_loaded_facts_version: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, default=0, server_default=sa.text("0")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(Timestamp)

    slot: Mapped[RelaySlot | None] = relationship(
        back_populates="endpoint", uselist=False
    )
    models: Mapped[list[EndpointModel]] = relationship(
        back_populates="endpoint", cascade="all, delete-orphan"
    )

    @property
    def is_live(self) -> bool:
        return self.revoked_at is None


class RelaySlot(Base):
    """One relay port from the configured range; free when unassigned."""

    __tablename__ = "relay_slots"
    __table_args__ = (
        sa.CheckConstraint("port BETWEEN 1025 AND 65535", name="port_bounded"),
        sa.CheckConstraint(
            "(endpoint_id IS NULL) = (assigned_at IS NULL)", name="assigned_shape"
        ),
        sa.Index(
            "uq_relay_slots_live_endpoint",
            "endpoint_id",
            unique=True,
            postgresql_where=sa.text("endpoint_id IS NOT NULL"),
        ),
    )

    port: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    endpoint_id: Mapped[UUID | None] = mapped_column(
        # A deleted endpoint takes its slot row; ensure_slots re-rows the port.
        sa.Uuid,
        sa.ForeignKey("model_endpoints.endpoint_id", ondelete="CASCADE"),
    )
    assigned_at: Mapped[datetime | None] = mapped_column(Timestamp)
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)

    endpoint: Mapped[ModelEndpoint | None] = relationship(back_populates="slot")


class EndpointModel(Base):
    """One model the probe saw on one endpoint, with its gateway alias."""

    __tablename__ = "endpoint_models"
    __table_args__ = (
        sa.CheckConstraint(
            f"octet_length(model_id) BETWEEN 1 AND {MODEL_ID_MAX_BYTES}",
            name="model_id_bounded",
        ),
        sa.CheckConstraint(
            f"gateway_alias ~ '{SELF_HOSTED_ALIAS_PATTERN}'",
            name="gateway_alias_shape",
        ),
        sa.CheckConstraint(
            "legacy_gateway_alias IS NULL OR "
            f"legacy_gateway_alias ~ '{SELF_HOSTED_ALIAS_PATTERN}'",
            name="legacy_gateway_alias_shape",
        ),
        sa.CheckConstraint(
            "default_reasoning_effort IS NULL OR length(default_reasoning_effort) > 0",
            name="default_reasoning_effort_not_empty",
        ),
        sa.CheckConstraint(
            "reasoning_style IS NULL OR length(reasoning_style) > 0",
            name="reasoning_style_not_empty",
        ),
        sa.CheckConstraint(
            "sampling_reasoning IS NULL OR length(sampling_reasoning) > 0",
            name="sampling_reasoning_not_empty",
        ),
        sa.CheckConstraint(
            "context_length IS NULL OR context_length > 0",
            name="context_length_positive",
        ),
        sa.CheckConstraint(
            "training_context_length IS NULL OR training_context_length > 0",
            name="training_context_length_positive",
        ),
        sa.CheckConstraint(
            "parameter_count IS NULL OR parameter_count > 0",
            name="parameter_count_positive",
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes > 0", name="size_bytes_positive"
        ),
        sa.CheckConstraint(
            "parallel_slots IS NULL OR parallel_slots > 0",
            name="parallel_slots_positive",
        ),
        sa.CheckConstraint(
            "declared_quantization IS NULL OR length(declared_quantization) > 0",
            name="declared_quantization_not_empty",
        ),
        sa.CheckConstraint(
            "(load_cache_type_kv IS NULL OR length(load_cache_type_kv) > 0) AND "
            "(load_speculative_type IS NULL OR length(load_speculative_type) > 0) AND "
            "(load_gpu_memory_mode IS NULL OR length(load_gpu_memory_mode) > 0)",
            name="load_settings_not_empty",
        ),
    )

    endpoint_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("model_endpoints.endpoint_id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: Exactly as the server reports it (``qwen/qwen3.8-27b``, ``gpt-oss:20b``).
    model_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    display_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    gateway_alias: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: The pre-quant name a moved row keeps registered, so frozen routes resolve.
    legacy_gateway_alias: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    #: Capability flags are tri-state: the generic ``/v1/models`` says nothing.
    supports_tools: Mapped[bool | None] = mapped_column(sa.Boolean)
    supports_vision: Mapped[bool | None] = mapped_column(sa.Boolean)
    supports_reasoning: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: Effort tiers the server states; null is unknown, empty is none stated.
    reasoning_efforts: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    default_reasoning_effort: Mapped[str | None] = mapped_column(sa.Text)
    #: How the server says the template switches reasoning, and whether it can.
    reasoning_style: Mapped[str | None] = mapped_column(sa.Text)
    reasoning_always_on: Mapped[bool | None] = mapped_column(sa.Boolean)
    context_length: Mapped[int | None] = mapped_column(sa.Integer)
    requested_load_options: Mapped[dict | None] = mapped_column(JSONB)
    loaded: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: Reproducibility facts advertised by the server; paths are never retained.
    model_format: Mapped[str | None] = mapped_column(sa.Text)
    quantization: Mapped[str | None] = mapped_column(sa.Text)
    #: The last report stated a build the vocabulary rejects; a declaration is no cover.
    quantization_unrecognized: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: SHA-256 of the rejected text, so a declaration made over it survives its repeat.
    rejected_quantization_digest: Mapped[str | None] = mapped_column(sa.Text)
    #: Typed by the owner; a probe wins, but after a rejected report this overrides.
    declared_quantization: Mapped[str | None] = mapped_column(sa.Text)
    #: The owner's sampling, sent by the deployment when a request has none;
    #: one column per `SAMPLING_FIELDS` row, read whole through `sampling`.
    sampling_temperature: Mapped[float | None] = mapped_column(sa.Float)
    sampling_top_p: Mapped[float | None] = mapped_column(sa.Float)
    sampling_top_k: Mapped[int | None] = mapped_column(sa.Integer)
    sampling_reasoning: Mapped[str | None] = mapped_column(sa.Text)
    training_context_length: Mapped[int | None] = mapped_column(sa.Integer)
    parameter_count: Mapped[int | None] = mapped_column(sa.BigInteger)
    size_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    parallel_slots: Mapped[int | None] = mapped_column(sa.Integer)
    speculative_decoding: Mapped[bool | None] = mapped_column(sa.Boolean)
    #: What the model's last Studio load reported, one column per `LOAD_SETTINGS`
    #: row, read whole through `load_settings`; NULL is a setting that was not set.
    load_cache_type_kv: Mapped[str | None] = mapped_column(sa.Text)
    load_speculative_type: Mapped[str | None] = mapped_column(sa.Text)
    load_gpu_memory_mode: Mapped[str | None] = mapped_column(sa.Text)
    load_llama_extra_args: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    server_build: Mapped[str | None] = mapped_column(sa.Text)
    #: The last probe cleared this model's copied facts for passing the byte budget.
    copied_over_budget: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: Set only by a passed RewardKit-shaped certification probe.
    judge_certified_at: Mapped[datetime | None] = mapped_column(Timestamp)
    judge_certification_reason: Mapped[str | None] = mapped_column(sa.Text)
    seen_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    disappeared_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: The gateway confirmed the deployment is gone; null means retry the delete.
    gateway_detached_at: Mapped[datetime | None] = mapped_column(Timestamp)

    endpoint: Mapped[ModelEndpoint] = relationship(back_populates="models")

    @property
    def is_listed(self) -> bool:
        return self.disappeared_at is None

    @property
    def effective_quantization(self) -> str | None:
        """Return the observed build or the owner's declaration; unknown if rejected."""
        return _effective_quantization(
            self.quantization,
            self.declared_quantization,
            self.quantization_unrecognized,
        )

    @property
    def build_refused(self) -> bool:
        """A rejected build binds the model unless it is known to be another format."""
        return self.quantization_unrecognized and gguf_format(self) is not False

    @property
    def sampling(self) -> SamplingValues | None:
        """The owner's set values; None when every field uses the server default."""
        return read_sampling(self, "sampling_")

    @sampling.setter
    def sampling(self, values: SamplingValues | None) -> None:
        """Replace the whole of the model's sampling."""
        write_sampling(self, "sampling_", values)

    @property
    def load_settings(self) -> LoadSettingValues:
        """The settings the model's last Studio load reported; empty when none set."""
        return read_load_settings(self, "load_")

    @load_settings.setter
    def load_settings(self, values: LoadSettingValues | None) -> None:
        """Replace the whole of the model's load settings."""
        write_load_settings(self, "load_", values)

    @property
    def studio_lane_facts(self) -> StudioLaneFacts:
        """Snapshot the shared registry of facts a live Studio status can overwrite."""
        return StudioLaneFacts(
            **{fact.name: getattr(self, fact.name) for fact in fields(StudioLaneFacts)}
        )

    def apply_studio_lane_status(self, live: StudioStatus) -> bool:
        """Apply the shared merge contract, reporting only a loaded-flag change."""
        before = self.studio_lane_facts
        updates = before.merge(
            live,
            model_id=self.model_id,
            declared_quantization=self.declared_quantization,
            non_gguf=gguf_format(self) is False,
        )
        for fact in fields(before):
            if fact.name in updates:
                setattr(self, fact.name, updates[fact.name])
        return before.loaded != self.loaded

    @property
    def reasoning_choices(self) -> tuple[str, ...]:
        """The reasoning values an owner may pick, from what the server reported."""
        return reasoning_choices(
            self.supports_reasoning, self.reasoning_style, self.reasoning_always_on
        )

    @property
    def run_sampling(self) -> SamplingValues | None:
        """What a run on the model uses and freezes: the owner's values plus the
        reasoning literal a model with a switch always has."""
        return effective_sampling(
            self.sampling,
            supports_reasoning=self.supports_reasoning,
            reasoning_style=self.reasoning_style,
            reasoning_always_on=self.reasoning_always_on,
        )


@dataclass(frozen=True)
class StudioLaneFacts:
    """One registry drives API snapshots and every worker-written Studio fact."""

    loaded: bool | None
    parallel_slots: int | None = field(metadata={"status": "parallel_slots"})
    context_length: int | None = field(
        metadata={"status": "context_length", "missing": "none"}
    )
    training_context_length: int | None = field(
        metadata={"status": "native_context_length", "missing": "none"}
    )
    # Review: an unusable report has a control character in an argument or passes the
    # copied budget; stored settings stand, as for an unreachable server.
    load_settings: LoadSettingValues = field(
        metadata={"status": "load_settings", "missing": "none"}
    )
    # PR 479: the active build keeps a UI-side variant change visible at admission.
    quantization: str | None = field(
        metadata={"status": "gguf_variant", "missing": "empty"}
    )
    quantization_unrecognized: bool
    rejected_quantization_digest: str | None
    judge_certified_at: datetime | None
    judge_certification_reason: str | None

    def merge(
        self,
        live: StudioStatus,
        *,
        model_id: str,
        declared_quantization: str | None,
        non_gguf: bool,
    ) -> dict[str, Any]:
        """Preserve absent facts and invalidate a certificate on served-fact drift."""
        updates: dict[str, Any] = {"loaded": model_id == live.active_model}
        if not updates["loaded"]:
            return updates
        for fact in fields(self):
            source = fact.metadata.get("status")
            if source is None:
                continue
            value = getattr(live, source)
            missing = fact.metadata.get("missing")
            if (missing == "none" and value is None) or (
                missing == "empty" and not value
            ):
                continue
            if fact.name == "quantization":
                # Codex security review (2026-11-28): a rejected build is unknown
                # unless declared over; a blank report is absent, as in the refresh.
                value, digest = stated_quantization(value)
                if value is None and digest is None:
                    continue
                (
                    updates["quantization_unrecognized"],
                    updates["rejected_quantization_digest"],
                ) = rejection_state(
                    value,
                    digest,
                    stored=(
                        self.quantization_unrecognized,
                        self.rejected_quantization_digest,
                    ),
                    declared=declared_quantization,
                )
            updates[fact.name] = value
        merged = replace(self, **updates)
        if self.judge_certified_at is not None and self.served_facts(
            declared_quantization, non_gguf
        ) != merged.served_facts(declared_quantization, non_gguf):
            updates.update(
                judge_certified_at=None,
                judge_certification_reason="the served model changed; certify again",
            )
        return updates

    def served_facts(
        self, declared_quantization: str | None, non_gguf: bool
    ) -> tuple[object, ...]:
        """Context, effective build and refusal define certification, not slots."""
        return (
            self.context_length,
            self.training_context_length,
            _effective_quantization(
                self.quantization, declared_quantization, self.quantization_unrecognized
            ),
            self.quantization_unrecognized and not non_gguf,
        )
