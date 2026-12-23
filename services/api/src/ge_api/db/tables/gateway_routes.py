"""Durable ownership of platform gateway keys; plaintext stays in SecretStore."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ge_api.db.base import Base, Timestamp, created_at, pg_enum
from ge_api.db.gateway_routes_sql import render_funding_route_check
from ge_api.db.load_setting_columns import read_load_settings, write_load_settings
from ge_api.db.sampling_columns import read_sampling, write_sampling
from ge_core.models.credential import CredentialProvider
from ge_core.models.load_settings import LoadSettingValues
from ge_core.models.sampling import SamplingValues
from ge_core.ports.gateway_route import GatewayProtocol
from ge_core.run_plugins import DEFAULT_ROLE, role_route_id

if TYPE_CHECKING:
    from ge_api.db.tables.jobs import JobSubmission


class JobGatewayRoute(Base):
    __tablename__ = "job_gateway_routes"
    __table_args__ = (
        sa.CheckConstraint(
            "token_id IS NULL OR length(token_id) BETWEEN 1 AND 500",
            name="token_id_bounded",
        ),
        sa.CheckConstraint(
            "length(secret_ref) BETWEEN 1 AND 1000",
            name="secret_ref_bounded",
        ),
        sa.CheckConstraint(
            "length(gateway_id) BETWEEN 1 AND 2000", name="gateway_id_bounded"
        ),
        sa.CheckConstraint(
            "length(key_alias) BETWEEN 1 AND 500", name="key_alias_bounded"
        ),
        sa.CheckConstraint("length(model) BETWEEN 1 AND 500", name="model_bounded"),
        sa.CheckConstraint(
            "judge_model IS NULL OR length(judge_model) BETWEEN 1 AND 500",
            name="judge_model_bounded",
        ),
        sa.CheckConstraint(
            "model_quantization IS NULL OR length(model_quantization) > 0",
            name="model_quantization_not_empty",
        ),
        sa.CheckConstraint(
            "judge_model_quantization IS NULL OR length(judge_model_quantization) > 0",
            name="judge_model_quantization_not_empty",
        ),
        sa.CheckConstraint(
            "model_default_reasoning_effort IS NULL OR "
            "length(model_default_reasoning_effort) > 0",
            name="model_default_reasoning_effort_not_empty",
        ),
        sa.CheckConstraint(
            "(model_sampling_reasoning IS NULL OR "
            "length(model_sampling_reasoning) > 0) AND "
            "(judge_model_sampling_reasoning IS NULL OR "
            "length(judge_model_sampling_reasoning) > 0)",
            name="sampling_reasoning_not_empty",
        ),
        sa.CheckConstraint(
            "(model_load_cache_type_kv IS NULL OR "
            "length(model_load_cache_type_kv) > 0) AND "
            "(model_load_speculative_type IS NULL OR "
            "length(model_load_speculative_type) > 0) AND "
            "(model_load_gpu_memory_mode IS NULL OR "
            "length(model_load_gpu_memory_mode) > 0) AND "
            "(model_parallel_slots IS NULL OR model_parallel_slots > 0)",
            name="model_load_settings_valid",
        ),
        sa.CheckConstraint(
            "protocol IN ('openai_compatible', 'anthropic_compatible')",
            name="protocol_supported",
        ),
        sa.CheckConstraint(
            "release_attempts >= 0", name="release_attempts_non_negative"
        ),
        sa.CheckConstraint(
            "(released_at IS NULL) OR (release_error IS NULL)",
            name="released_has_no_error",
        ),
        sa.CheckConstraint(render_funding_route_check(), name="funding_route_coherent"),
        sa.Index(
            "ix_job_gateway_routes_unreleased",
            "created_at",
            postgresql_where=sa.text("released_at IS NULL"),
        ),
    )

    job_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("job_submissions.job_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    key_alias: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The gateway judge alias the verifier calls (ticket 144); since STA-101 a
    #: fresh run reaches it on its judge-only key, never the agent's.
    judge_model: Mapped[str | None] = mapped_column(sa.Text)
    model_quantization: Mapped[str | None] = mapped_column(sa.Text)
    judge_model_quantization: Mapped[str | None] = mapped_column(sa.Text)
    #: The self-hosted model's context window as its server ran it at submission.
    model_context_length: Mapped[int | None] = mapped_column(sa.Integer)
    judge_model_context_length: Mapped[int | None] = mapped_column(sa.Integer)
    #: Whether this run's agents were told to compact against that window; false
    #: for every route that sent no compaction setting, older ones included.
    compaction: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    #: The self-hosted model's reasoning facts, frozen with its quantization.
    model_supports_reasoning: Mapped[bool | None] = mapped_column(sa.Boolean)
    model_default_reasoning_effort: Mapped[str | None] = mapped_column(sa.Text)
    #: The self-hosted model's sampling at submission, one column per
    #: `SAMPLING_FIELDS` row; NULL is the server's default.
    model_sampling_temperature: Mapped[float | None] = mapped_column(sa.Float)
    model_sampling_top_p: Mapped[float | None] = mapped_column(sa.Float)
    model_sampling_top_k: Mapped[int | None] = mapped_column(sa.Integer)
    model_sampling_reasoning: Mapped[str | None] = mapped_column(sa.Text)
    #: The Studio model's load settings and lanes at submission, one column per
    #: `LOAD_SETTINGS` row; NULL is a setting the load did not set.
    model_load_cache_type_kv: Mapped[str | None] = mapped_column(sa.Text)
    model_load_speculative_type: Mapped[str | None] = mapped_column(sa.Text)
    model_load_gpu_memory_mode: Mapped[str | None] = mapped_column(sa.Text)
    model_load_llama_extra_args: Mapped[list[str] | None] = mapped_column(
        ARRAY(sa.Text)
    )
    model_parallel_slots: Mapped[int | None] = mapped_column(sa.Integer)
    #: The same, for a self-hosted judge whose deployment samples the grading calls.
    judge_model_sampling_temperature: Mapped[float | None] = mapped_column(sa.Float)
    judge_model_sampling_top_p: Mapped[float | None] = mapped_column(sa.Float)
    judge_model_sampling_top_k: Mapped[int | None] = mapped_column(sa.Integer)
    judge_model_sampling_reasoning: Mapped[str | None] = mapped_column(sa.Text)
    protocol: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default=GatewayProtocol.OPENAI_COMPATIBLE.value
    )
    token_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: The verifier's judge-only key (STA-101), set when a fresh run names a gateway
    #: judge; NULL on regrades and on routes from before, whose one key lists both.
    judge_secret_ref: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    judge_token_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    funding_route: Mapped[str] = mapped_column(
        sa.Text, nullable=False, default="platform", server_default="platform"
    )
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
    )
    #: The key admission certified this route's model and price for; launch
    #: refuses once an in-place edit has replaced it. None on older routes.
    credential_secret_ref: Mapped[str | None] = mapped_column(sa.Text)
    provider: Mapped[CredentialProvider | None] = mapped_column(
        pg_enum(CredentialProvider, "credential_provider"),
    )
    upstream_model: Mapped[str | None] = mapped_column(sa.Text)
    #: The gateway entry this route's key serves `model` from: a login's entry on an
    #: own-key route, the endpoint model's alias on a self-hosted one; jobs share it.
    deployment_alias: Mapped[str | None] = mapped_column(sa.Text)
    input_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    output_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    cache_read_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    cache_creation_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    #: One request fee, in USD. A resubmit rebuilds the quote from this row;
    #: reprice writes the fee here; zero is fee-free, NULL is unknown on legacy rows.
    request_cost: Mapped[float | None] = mapped_column(sa.Float)
    catalog_endpoint: Mapped[str | None] = mapped_column(sa.Text)
    catalog_observed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)
    release_attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, server_default="0"
    )
    release_error: Mapped[str | None] = mapped_column(sa.Text)

    job: Mapped[JobSubmission] = relationship(back_populates="gateway_route")

    @hybrid_property
    def entry_model(self) -> str:
        """The gateway entry serving this route's model: its own when it names one,
        else the model itself (a platform route, or a self-hosted one from before)."""
        return self.deployment_alias or self.model

    @entry_model.inplace.expression
    @classmethod
    def _entry_model_expression(cls) -> sa.ColumnElement[str]:
        """The same choice in SQL, for joins against an endpoint model's alias."""
        return sa.func.coalesce(cls.deployment_alias, cls.model)

    @hybrid_property
    def is_byok(self) -> bool:
        """Whether the route runs on a caller's own key: it names a credential, and
        the owner's keys name none (the `funding_route` column only restates this)."""
        return self.credential_id is not None

    @is_byok.inplace.expression
    @classmethod
    def _is_byok_expression(cls) -> sa.ColumnElement[bool]:
        """The same fact in SQL, for selects that must not read `funding_route`."""
        return cls.credential_id.is_not(None)

    @property
    def model_sampling(self) -> SamplingValues | None:
        """The sampling frozen at submission; None when the model had none set."""
        return read_sampling(self, "model_sampling_")

    @model_sampling.setter
    def model_sampling(self, values: SamplingValues | None) -> None:
        """Freeze the whole of the model's sampling on this route."""
        write_sampling(self, "model_sampling_", values)

    @property
    def model_load_settings(self) -> LoadSettingValues:
        """The load settings frozen at submission; empty when the model had none."""
        return read_load_settings(self, "model_load_")

    @model_load_settings.setter
    def model_load_settings(self, values: LoadSettingValues | None) -> None:
        """Freeze the whole of the model's load settings on this route."""
        write_load_settings(self, "model_load_", values)

    @property
    def judge_model_sampling(self) -> SamplingValues | None:
        """The self-hosted judge's sampling frozen at submission; None when unset."""
        return read_sampling(self, "judge_model_sampling_")

    @judge_model_sampling.setter
    def judge_model_sampling(self, values: SamplingValues | None) -> None:
        """Freeze the whole of the judge model's sampling on this route."""
        write_sampling(self, "judge_model_sampling_", values)


class GatewayLoginModel(Base):
    """One login's lasting gateway entry for one provider model: what the gateway
    was last told, so a run writes it again only when the key or price changed."""

    __tablename__ = "gateway_login_models"
    __table_args__ = (
        sa.Index("ix_gateway_login_models_credential_id", "credential_id"),
    )

    deployment_alias: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
        nullable=False,
    )
    upstream_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    api_base: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The key version the entry holds; a rotated key makes the row stale.
    credential_secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False)
    input_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    output_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    cache_read_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    cache_creation_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    #: One request fee, in USD, last sent on this entry. Null is an unrecorded
    #: rate; zero is fee-free.
    request_cost: Mapped[float | None] = mapped_column(sa.Float)
    #: Whether the entry carries LiteLLM cache markers (provider row, probe 2026-10-18).
    cache_markers: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false(), default=False
    )
    #: Request fields the entry drops (provider row); NULL drops none.
    drop_params: Mapped[list[str] | None] = mapped_column(ARRAY(sa.Text))
    registered_at: Mapped[datetime] = mapped_column(Timestamp, nullable=False)
    #: Set once the entry is deleted from the gateway after its login was revoked.
    removed_at: Mapped[datetime | None] = mapped_column(Timestamp)


class GatewayKeyCredential(Base):
    """One saved API key as the gateway holds it for SE keys, written on first use;
    with a row its edits reach the gateway, with none it never left the vault."""

    __tablename__ = "gateway_key_credentials"

    #: No code deletes a saved key's row (revoke and account deletion keep it), and
    #: RESTRICT refuses a hand delete of one the gateway has held, so no ask is needed.
    credential_id: Mapped[UUID] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
        primary_key=True,
    )
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The saved key's fingerprint the gateway holds; compared, never a secret.
    synced_fingerprint: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The name its credential sits under; a rename blanks this one and holds the new.
    synced_name: Mapped[str | None] = mapped_column(sa.Text)
    #: Set once the credential landed; the row exists before that, so an edit made
    #: during a first use still reaches the gateway.
    registered_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Set once its value is blanked after a revoke.
    retired_at: Mapped[datetime | None] = mapped_column(Timestamp)


class SeKeyAccess(Base):
    """One SE key the gateway may hold, written before its mint so a lost answer is
    still revoked; it stores no key text, only the prefix its alias derives from."""

    __tablename__ = "se_key_access"

    prefix: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("api_keys.prefix", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        sa.Text,
        sa.ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: The gateway that minted it, the only one a revoke can reach it on.
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Set once its LiteLLM key is revoked.
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: Set once `mint_se_key` succeeds; NULL when mint failed or never finished.
    minted_at: Mapped[datetime | None] = mapped_column(Timestamp)


class GatewaySyncAsk(Base):
    """One change the gateway must follow, appended by triggers in the writing commit;
    the worker settles each subject and deletes the asks it answered."""

    __tablename__ = "gateway_sync_asks"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('saved_key', 'saved_key_write', 'se_key', 'record_switch')",
            name="kind",
        ),
        sa.CheckConstraint(
            "kind <> 'saved_key_write' OR (gateway_id IS NOT NULL AND "
            "saved_key_name IS NOT NULL AND hold_deadline_at IS NOT NULL)",
            name="saved_key_write_fields",
        ),
        sa.Index("ix_gateway_sync_asks_kind_subject", "kind", "subject"),
    )

    ask_id: Mapped[int] = mapped_column(
        sa.BigInteger, sa.Identity(always=True), primary_key=True
    )
    #: `saved_key` (subject: a credential id), `se_key` (subject: a LiteLLM token) or
    #: `record_switch` (subject: a user id).
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The gateway an `se_key` token lives on, kept so a deleted row can still stop it.
    gateway_id: Mapped[str | None] = mapped_column(sa.Text)
    #: The saved name and deadline for a first-use write, without its key material.
    saved_key_name: Mapped[str | None] = mapped_column(sa.Text)
    hold_deadline_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )
    write_settled_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True)
    )


def _own_route_id(context: DefaultExecutionContext) -> UUID:
    """A route row's `route_id` when none is given: its role's `role_route_id`."""
    values = context.get_current_parameters()
    return role_route_id(values["run_id"], values.get("role", DEFAULT_ROLE))


class PluginRunGatewayRoute(Base):
    """A plugin run's or Task QA session's own-key gateway route: frozen at launch,
    its key minted when the worker starts the run and revoked when the run ends."""

    __tablename__ = "plugin_run_gateway_routes"
    __table_args__ = (
        sa.CheckConstraint(
            "protocol IN ('openai_compatible', 'anthropic_compatible')",
            name="protocol_supported",
        ),
        # The reconcile reads only ended, unreleased routes, oldest first.
        sa.Index(
            "ix_plugin_run_gateway_routes_pending_release",
            "ended_at",
            postgresql_where=sa.text("ended_at IS NOT NULL AND released_at IS NULL"),
        ),
    )

    #: The plugin run's analysis id, or a Task QA session's id. No foreign key: a run
    #: deleted while it executes keeps this row, so its finish still revokes the key.
    run_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    #: The plugin role this route serves; a run holds one route per role.
    role: Mapped[str] = mapped_column(
        sa.Text,
        primary_key=True,
        default=DEFAULT_ROLE,
        server_default=DEFAULT_ROLE,
    )
    #: The id the gateway knows this route by (`role_route_id`): its key alias, secret
    #: and revoke backoff are named by it, so one run's roles never share a key.
    route_id: Mapped[UUID] = mapped_column(
        sa.Uuid, nullable=False, unique=True, default=_own_route_id
    )
    gateway_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    key_alias: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: The provider-qualified model, as job routes name it (`anthropic/<id>`).
    model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: The name the CLI asks for; the run's key serves only this one.
    cli_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    protocol: Mapped[str] = mapped_column(sa.Text, nullable=False)
    token_id: Mapped[str | None] = mapped_column(sa.Text, unique=True)
    secret_ref: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    #: NULL only on a team seat the platform's gateway serves with no saved key, whose
    #: `credential_secret_ref` and `catalog_observed_at` are NULL with it.
    credential_id: Mapped[UUID | None] = mapped_column(
        sa.Uuid,
        sa.ForeignKey("user_credentials.credential_id", ondelete="RESTRICT"),
    )
    credential_secret_ref: Mapped[str | None] = mapped_column(sa.Text)
    provider: Mapped[CredentialProvider] = mapped_column(
        pg_enum(CredentialProvider, "credential_provider"), nullable=False
    )
    upstream_model: Mapped[str] = mapped_column(sa.Text, nullable=False)
    deployment_alias: Mapped[str] = mapped_column(sa.Text, nullable=False)
    input_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    output_cost_per_token: Mapped[float | None] = mapped_column(sa.Float)
    cache_read_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    cache_creation_input_token_cost: Mapped[float | None] = mapped_column(sa.Float)
    request_cost: Mapped[float | None] = mapped_column(sa.Float)
    #: Legacy routes must refresh before their first fee-aware registration.
    request_cost_known: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
    catalog_endpoint: Mapped[str | None] = mapped_column(sa.Text)
    catalog_observed_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()
    released_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When the run holding the key ended; ended but not released is a revoke the
    #: worker's reconcile retries. A conversation's next generation clears it.
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)
    #: When the route's current key was minted; a conversation mints one per
    #: generation, so the stale-entry sweep ages the key by this, not the row.
    minted_at: Mapped[datetime | None] = mapped_column(Timestamp)


#: Static predicate shared by the TTFT query and its index, including on generic plans.
TTFT_CALL_PREDICATE = (
    "key_kind = 'job' AND status = 'success' AND started_at IS NOT NULL "
    "AND (first_token_at >= started_at OR session <> '')"
)


class GatewayCallRecord(Base):
    """One gateway call's record, indexed from its GCS object's finalize notice: the
    object holds the request and response, this row holds what lists and sums need."""

    __tablename__ = "gateway_call_records"
    __table_args__ = (
        sa.Index("ix_gateway_call_records_user_started", "user_id", "started_at"),
        sa.Index("ix_gateway_call_records_object_created_at", "object_created_at"),
        sa.Index("ix_gateway_call_records_user_session", "user_id", "session"),
        sa.Index(
            "ix_gateway_call_records_ttft",
            "job_id",
            "model",
            postgresql_where=sa.text(TTFT_CALL_PREDICATE),
        ),
        sa.Index(
            "ix_gateway_call_records_user_se_key_started",
            "user_id",
            "se_key_prefix",
            "started_at",
            postgresql_where=sa.text("se_key_prefix IS NOT NULL"),
        ),
        sa.Index(
            "ix_gateway_call_records_user_created_object",
            "user_id",
            "created_at",
            "object_name",
        ),
        sa.Index(
            "ix_gateway_call_records_user_se_key_run_summary",
            "user_id",
            "se_key_prefix",
            "run_summary_id",
            postgresql_where=sa.text("run_summary_id IS NOT NULL"),
        ),
    )

    #: The object under `users/<user>/sessions/<session>/` in the call-records bucket.
    object_name: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    call_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    user_id: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: `se` for an SE key's call, `job` for a job's.
    key_kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    #: Public prefix of the SE key that made the call; NULL for job keys or older rows.
    se_key_prefix: Mapped[str | None] = mapped_column(sa.Text)
    job_id: Mapped[str | None] = mapped_column(sa.Text)
    trial_id: Mapped[str | None] = mapped_column(sa.Text)
    saved_key: Mapped[str | None] = mapped_column(sa.Text)
    session: Mapped[str | None] = mapped_column(sa.Text)
    #: The run summary that has counted this call; NULL means it is still pending.
    run_summary_id: Mapped[str | None] = mapped_column(sa.Text)
    agent: Mapped[str | None] = mapped_column(sa.Text)
    parent_agent: Mapped[str | None] = mapped_column(sa.Text)
    trace_id: Mapped[str | None] = mapped_column(sa.Text)
    traceparent: Mapped[str | None] = mapped_column(sa.Text)
    model: Mapped[str | None] = mapped_column(sa.Text)
    provider: Mapped[str | None] = mapped_column(sa.Text)
    #: `success`, `failure` or `client_disconnected`.
    status: Mapped[str] = mapped_column(sa.Text, nullable=False)
    error_code: Mapped[str | None] = mapped_column(sa.Text)
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    first_token_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)
    duration_ms: Mapped[int | None] = mapped_column(sa.BigInteger)
    prompt_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    completion_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cache_read_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(sa.BigInteger)
    cost_usd: Mapped[Decimal | None] = mapped_column(sa.Numeric)
    size_bytes: Mapped[int | None] = mapped_column(sa.BigInteger)
    object_created_at: Mapped[datetime | None] = mapped_column(Timestamp)
    created_at: Mapped[datetime] = created_at()


class GatewayKeyRun(Base):
    """One SE key's aggregate for a run; call records govern retention, and a reader
    must check the owner before using it."""

    __tablename__ = "gateway_key_runs"
    __table_args__ = (
        sa.Index(
            "ix_gateway_key_runs_user_se_key_started_run",
            "user_id",
            "se_key_prefix",
            sa.text("started_at DESC NULLS LAST"),
            sa.text("run_id DESC"),
        ),
    )

    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    se_key_prefix: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    run_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    has_session: Mapped[bool] = mapped_column(sa.Boolean, nullable=False)
    call_count: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    prompt_tokens_known: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    completion_tokens_known: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cache_read_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cache_read_tokens_known: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cache_write_tokens: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cache_write_tokens_known: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    cost_usd: Mapped[Decimal] = mapped_column(sa.Numeric, nullable=False)
    cost_usd_known: Mapped[int] = mapped_column(sa.BigInteger, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(Timestamp)
    ended_at: Mapped[datetime | None] = mapped_column(Timestamp)


class GatewayCallDeletion(Base):
    """The latest requested cutoff and whether its storage cleanup still waits."""

    __tablename__ = "gateway_call_deletions"

    user_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    cutoff: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)
    account_deleted: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.false()
    )
    pending: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, server_default=sa.true()
    )
    generation: Mapped[int] = mapped_column(
        sa.BigInteger, nullable=False, server_default="0"
    )


class GatewayCallWork(Base):
    """Call-record work and private workflow cleanups on the same worker wake."""

    __tablename__ = "gateway_call_work"
    __table_args__ = (
        sa.CheckConstraint(
            "kind IN ('delete', 'backfill', 'expiry', 'workflow')", name="kind"
        ),
        sa.Index("ix_gateway_call_work_kind_subject", "kind", "subject"),
    )

    work_id: Mapped[int] = mapped_column(sa.BigInteger, sa.Identity(), primary_key=True)
    kind: Mapped[str] = mapped_column(sa.Text, nullable=False)
    subject: Mapped[str] = mapped_column(sa.Text, nullable=False)
