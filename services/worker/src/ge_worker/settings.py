"""Worker configuration.

Only what the loop needs. Everything about *how* a job runs -- the Harbor
binary, the `--env` provider, concurrency -- belongs to `ge_core.Settings`
(`GE_RUNNER__*`) and is read through the `JobRunner` port. Restating any of it
here would create a second place the runner is configured, and the two would
disagree the first time someone changed one.
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import Field, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from ge_core.config import default_mcp_catalog_root
from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE
from ge_worker.workflows.retry import STEP_RETRY, attempts_to_ceiling

DEFAULT_RECONCILE_INTERVAL_SECONDS = 300

if TYPE_CHECKING:
    from ge_api.settings import ApiSettings
    from ge_core.config import Settings


def cli_model_listing_enabled(settings: Settings, api: ApiSettings) -> bool:
    """List on the opted-in VM or a direct loopback database created by `dev:db`."""
    if settings.cli_model_listing_enabled:
        return True
    if api.cloud_sql_instance or not api.database_url:
        return False
    url = make_url(api.database_url)
    return (
        url.get_backend_name() == "postgresql"
        and url.host in {"localhost", "127.0.0.1", "::1", "[::1]"}
        and not url.query
        and (url.database or "").startswith("ge_test_dev_")
        and url.database != "ge_test_dev_"
    )


class WorkerSettings(BaseSettings):
    """Worker process settings, read from `GE_WORKER_*` variables and `.env`."""

    model_config = SettingsConfigDict(
        env_prefix="GE_WORKER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: Routing keys this worker claims. A second *pool* for a different kind of
    #: job is a new value here, not a new service -- and a single dev or CI
    #: process claims every configured kind, which is why this is a list rather
    #: than the string it started as. Splitting them is then a deployment decision
    #: (`GE_WORKER_KINDS='["validity_gate"]'`) rather than a code change, which
    #: is what the `kind` column on `job_submissions` was for.
    kinds: list[str] = Field(
        default_factory=lambda: [
            "harbor_run",
            "validity_gate",
            "trial_analyze",
            "image_build",
        ]
    )
    #: Harbor's `--env` provider for jobs submitted without one: "docker"
    #: locally, "gke" in cloud (D12).
    environment: str = "docker"
    #: Reviewed MCP components mounted into this worker deployment.
    mcp_catalog_root: Path = Field(default_factory=default_mcp_catalog_root)

    # Review: `scores` stays in the default: a laptop's lone worker drains what its
    # API queues. Production's `worker` names its queues in compose, without this one.
    #: Task queues this process serves (`main`); one process may serve all six.
    serves: list[
        Literal["shared", "host", "control", "imports", "scores", "finish"]
    ] = [
        "shared",
        "host",
        "control",
        "imports",
        "scores",
        "finish",
    ]
    #: How often a launched job's runtime status is read by its poll activity.
    poll_interval_seconds: float = Field(default=10.0, gt=0)
    #: Poll activities one process runs at once: one per running job it serves.
    max_concurrent_activities: int = Field(default=1000, gt=0)
    #: Import activities the imports worker runs at once; raise it as imports grow.
    max_concurrent_imports: int = Field(default=100, gt=0)
    #: How long a long step may go unheard before Temporal retries it elsewhere.
    activity_heartbeat_seconds: float = Field(default=120.0, gt=0)
    #: Bounded so one tick cannot launch a hundred Harbor processes at once and
    #: take the host down. Throughput comes from more workers, not a bigger
    #: batch.
    max_launches_per_tick: int = 4
    #: Failed group source jobs evaluated atomically per tick.
    max_run_group_retry_sources_per_tick: int = Field(default=16, gt=0, le=100)
    #: Escalate repeated revocation failures without abandoning cleanup: the terminal
    #: ack's and finish's tries, then the release step's until its wait stops growing.
    gateway_release_escalation_attempts: int = Field(
        default=attempts_to_ceiling(STEP_RETRY) + 2, gt=0, le=100
    )
    #: Deployment-wide capacity for this database and configured kind pool.
    #: Workers serialize count-and-claim through a database advisory lock;
    #: without it, the per-tick bound merely ramps toward an unbounded total.
    max_running_jobs: int = Field(default=4, gt=0)
    #: Evaluation VMs running at once across every `uses_vm` lane (`ge_core.lanes`).
    #: A safety ceiling: quota pacing, group caps and Studio lanes throttle first.
    max_concurrent_vms: int = Field(default=100, gt=0)
    #: Attempts at the *job* level -- launching Harbor, collecting its output.
    #: Retries of individual trials are Harbor's (`max_retries`), and adding a
    #: second retry policy here would multiply with theirs.
    max_attempts: int = 3
    retry_backoff_seconds: int = Field(default=30, ge=0, le=86_400)

    #: The verifier image whose judge registry must agree with ours before this
    #: worker will run anything (`verifier_parity`). Defaults to the same
    #: constant task scaffolding writes into every generated `task.toml`, so the
    #: check follows the platform's own answer to "which verifier" rather than
    #: adding a second one that can be set to something nothing else uses.
    #: Override per deployment (`GE_WORKER_VERIFIER_IMAGE=...`) when a pool runs
    #: against a staged image before the scaffold default moves.
    verifier_image: str = DEFAULT_VERIFIER_IMAGE

    #: How often remote lanes scan for jobs and secrets no live GE row explains
    #: (ticket 121); `0` disables provider scans but keeps shared workflow recovery.
    reconcile_interval_seconds: int = DEFAULT_RECONCILE_INTERVAL_SECONDS
    #: How often the vault orphan sweep runs (`collect_orphaned_secrets`); 0 disables.
    secret_gc_interval_seconds: int = Field(default=7 * 24 * 3600, ge=0)
    #: How often the harness CLI release catalog re-syncs from npm; 0 disables.
    harness_release_sync_interval_seconds: int = Field(default=3600, ge=0)
    #: The main VM closes finished jobs' open usage attempts for the billing job.
    usage_close_enabled: bool = False
    #: The `ge-billing` job's export table, `project.dataset.table`; bills that project.
    billing_export_table: str = ""
    #: A bill line's usage day is reported as a jump at or above this many dollars...
    cost_jump_floor_usd: Decimal = Field(default=Decimal(1), gt=0)
    #: ...and this multiple of the line's own prior seven-day average (`cost_jumps`).
    cost_jump_multiple: Decimal = Field(default=Decimal(3), gt=0)
    #: CLI model listings run at once on the main VM, one per consumer lane (KTD3).
    cli_model_listing_concurrency: int = Field(default=2, ge=1, le=8)
    #: The Cloud Run job in-app plugins run in (`infra/control-plane`); with no project
    #: set, launched plugin runs fail at once saying so.
    plugin_run_project: str | None = None
    task_qa_api_url: str = ""
    plugin_run_region: str = "us-east1"
    plugin_run_job: str = "ge-plugin-run"
    #: The job's account, the one reader each run's `ge-plugin-<id>` secret names.
    plugin_run_service_account: str | None = None
    #: The topic Batch plugin jobs publish state changes to (`ge-plugin-batch-events`).
    plugin_batch_events_topic: str | None = None

    #: Pull subscriptions this deployment reads: Batch job state changes, Cloud Run
    #: execution ends and live-relay object writes. Unset, the provider reconcile finds
    #: every change, and an open trial stream updates only on job events.
    batch_events_subscription: str | None = None
    run_events_subscription: str | None = None
    #: State changes of plugin runs on the Batch lane (`ge-plugin-batch-events`).
    plugin_batch_events_subscription: str | None = None
    relay_events_subscription: str | None = None
    #: Call-record object writes (`infra/litellm/gcp/call_records.tf`); unset, records
    #: are kept in GCS but not indexed.
    gateway_calls_subscription: str | None = None
    #: Explicit bucket for installations that do not subscribe to finalize notices.
    gateway_calls_bucket: str | None = Field(
        default=None, pattern=r"^[a-z0-9-]+-gateway-calls$"
    )
    #: No automatic call-record expiry until the retention policy is chosen.
    gateway_calls_retention_days: int | None = Field(default=None, gt=0)
    #: The project whose pull subscriptions this deployment reads for plugin triggers
    #: (`<manifest subscription>-<deployment>`); unset, no trigger is consumed.
    plugin_trigger_project: str | None = None
    #: One runner-build recovery hint per existing estate reconcile, never per build.
    build_events_recovery_topic: str | None = Field(
        default=None,
        pattern=r"^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/topics/ge-runner-build-recovery$",
    )

    @field_validator(
        "batch_events_subscription",
        "run_events_subscription",
        "plugin_batch_events_subscription",
        "relay_events_subscription",
        "gateway_calls_subscription",
        "gateway_calls_bucket",
        "plugin_trigger_project",
        "build_events_recovery_topic",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """An empty value (compose with no VM metadata) means no subscription."""
        return value or None

    @field_validator("gateway_calls_retention_days", mode="before")
    @classmethod
    def _empty_retention_is_unset(cls, value: object) -> object:
        """An empty setting is unset; zero remains invalid."""
        return None if value == "" else value

    @model_validator(mode="after")
    def _build_recovery_requires_reconcile(self) -> WorkerSettings:
        """An enabled recovery producer must keep remote provider scans active."""
        # Review finding shown invalid: only `reconcile_remote_lanes` publishes the
        # build recovery hint, and it skips remote provider scans at 0, so without
        # this guard such a stack would start and never publish it.
        if self.build_events_recovery_topic and self.reconcile_interval_seconds <= 0:
            raise ValueError("runner build event recovery requires estate reconcile")
        return self

    @model_validator(mode="after")
    def _retention_requires_a_bucket(self) -> WorkerSettings:
        """Expiry deletes from the call-record bucket, so retention must name one."""
        if self.gateway_calls_retention_days is None:
            return self
        from ge_worker.call_record_deletion import bucket_name_for_subscription

        if (
            bucket_name_for_subscription(
                self.gateway_calls_subscription, self.gateway_calls_bucket
            )
            is None
        ):
            raise ValueError("call-record retention requires a gateway calls bucket")
        return self

    @field_validator("plugin_run_job", "plugin_run_region", mode="before")
    @classmethod
    def _empty_keeps_default(cls, value: object, info: ValidationInfo) -> object:
        """An empty value (compose with no VM metadata) keeps the default."""
        if value == "" and info.field_name is not None:
            return cls.model_fields[info.field_name].default
        return value

    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()
