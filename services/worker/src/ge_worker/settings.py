"""Worker configuration.

Only what the loop needs. Everything about *how* a job runs -- the Harbor
binary, the `--env` provider, concurrency -- belongs to `ge_core.Settings`
(`GE_RUNNER__*`) and is read through the `JobRunner` port. Restating any of it
here would create a second place the runner is configured, and the two would
disagree the first time someone changed one.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from ge_core.config import default_mcp_catalog_root
from ge_core.harbor.scaffold import DEFAULT_VERIFIER_IMAGE


class WorkerSettings(BaseSettings):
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
    kinds: list[str] = [
        "harbor_run",
        "validity_gate",
        "trial_analyze",
        "image_build",
    ]
    #: Harbor's `--env` provider for jobs submitted without one: "docker"
    #: locally, "gke" in cloud (D12).
    environment: str = "docker"
    #: Reviewed MCP components mounted into this worker deployment.
    mcp_catalog_root: Path = Field(default_factory=default_mcp_catalog_root)

    #: How long a claim is valid before the sweeper reclaims it. Comfortably
    #: longer than a poll interval: a lease that can expire between two polls
    #: of a healthy worker would have jobs stolen from underneath it.
    lease_seconds: int = 300
    poll_interval_seconds: float = 2.0
    #: Bounded so one tick cannot launch a hundred Harbor processes at once and
    #: take the host down. Throughput comes from more workers, not a bigger
    #: batch.
    max_launches_per_tick: int = 4
    max_aws_launches_per_tick: int = Field(default=500, gt=0, le=10000)
    #: Failed group source jobs evaluated atomically per tick.
    max_run_group_retry_sources_per_tick: int = Field(default=16, gt=0, le=100)
    #: Runner cancellation can wait through graceful and forced shutdown. Keep
    #: a single tick bounded so a cancellation backlog cannot stall launches
    #: and polling for minutes at a time.
    max_cancellations_per_tick: int = Field(default=4, gt=0)
    #: Bound and parallelize terminal key cleanup so one proxy outage cannot
    #: stall cancellation, polling, and launch lanes for a whole tick.
    max_gateway_releases_per_tick: int = Field(default=8, gt=0, le=32)
    #: Escalate repeated revocation failures without abandoning cleanup.
    gateway_release_escalation_attempts: int = Field(default=3, gt=0, le=100)
    #: Deployment-wide capacity for this database and configured kind pool.
    #: Workers serialize count-and-claim through a database advisory lock;
    #: without it, the per-tick bound merely ramps toward an unbounded total.
    max_running_jobs: int = Field(default=4, gt=0)
    #: Separate cap for remote lanes (`gcpbatch`): a Batch job holds a slot for
    #: its whole VM lifetime and must not starve local docker launches (121).
    max_running_remote_jobs: int = Field(default=16, gt=0)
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

    #: How often the remote-lane reconciler sweeps the estate for jobs and
    #: secrets no live GE job explains (ticket 121). Provider-first, both
    #: directions; `0` disables it.
    reconcile_interval_seconds: int = 300
    #: Rotate a stored subscription token this long before it expires (166).
    credential_refresh_lead_seconds: int = Field(default=6 * 3600, ge=0)
    #: Tasks whose runtime facts are indexed per reconcile pass; 0 disables (166).
    runtime_index_batch: int = Field(default=64, ge=0, le=1000)

    #: How often the CheaperInference platform catalog resyncs so its 24 h
    #: admission window never lapses (420); `0` disables it, 12 h is the ceiling.
    cheaperinference_sync_interval_seconds: int = Field(
        default=6 * 3600, ge=0, le=12 * 3600
    )

    #: 233c-2 review finding 6: which `RUNNER_IMAGE_BUILD_EXECUTORS` rows this
    #: pool can run -- a worker with no SSH path to beast never claims one.
    runner_image_build_executors: list[str] = ["beast_ssh"]

    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()
