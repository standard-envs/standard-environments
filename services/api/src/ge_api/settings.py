"""API configuration.

`ge_core.Settings` owns every *port* setting -- storage backend, identity
backend, runner environment, queue, meter. This class owns only what is specific
to running an HTTP service in front of them: a database URL and CORS.

Keeping them separate matters because the worker reads the same `ge_core`
settings and none of these. Folding a database URL into `ge_core.Settings` would
put a service concern into the shared contracts package and make every consumer
of the ports carry it.

Blob storage defaults to the filesystem. The database has no default: development
runs on Cloud SQL through the proxy, and a working local default let a process with
no `.env` run against a stale copy (2026-09-20). `GE_API_DATABASE_URL` names it.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ge_core.config import StorageSettings
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.ports.model_gateway import MODEL_LIST_REFRESH_SECONDS
from ge_core.task_taxonomy import (
    SUBSCRIPTION_ROUTES_DEFAULT,
    TAXONOMY_CONFIDENCE_BAR,
    parse_subscription_routes,
)

#: Per-task byte ceiling dataset admission and import enforce unless overridden.
DEFAULT_MAX_TASK_BYTES = 8 * 1024**3

#: The product name every API string reads, held equal to `web/src/lib/site.ts`'s
#: SITE_NAME by test_product_name.py.
PRODUCT_NAME = "Standard Environments"


class CredentialModelCatalog(BaseModel):
    """Selectable models proven for one exact credential pathway."""

    provider: CredentialProvider
    kind: CredentialKind
    choices: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)

    @model_validator(mode="after")
    def choices_are_unique(self) -> CredentialModelCatalog:
        if len(self.choices) != len(set(self.choices)):
            raise ValueError("credential model choices must be unique")
        return self


def _default_credential_model_catalogs() -> list[CredentialModelCatalog]:
    """No credential path defaults to a literal catalog (ticket 191).

    Every provider that can enumerate a catalog now has a row in
    ``ge_cli_core.models.model_providers`` and serves it live; a provider with no
    row and no stored key shows why, never a hard-coded list. The type stays
    for a deployment that must pin an unreviewed path's choices explicitly.
    """
    return []


class DatabaseNotConfigured(RuntimeError):
    """Nothing named a database; there is deliberately no default to fall back to."""


class ApiSettings(BaseSettings):
    """The API's settings, from `GE_API_*` environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="GE_API_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: asyncpg DSN from `GE_API_DATABASE_URL`; empty means none was configured.
    #: Read it through `required_database_url`, which refuses instead of guessing.
    database_url: str = ""
    #: Cloud SQL instance (`project:region:name`) the app connects to in-process
    #: with the IAM user and database `database_url` names; empty uses the URL as is.
    cloud_sql_instance: str = ""
    #: Service account the gcloud login acts as there; empty uses the login itself.
    cloud_sql_impersonate: str = ""
    #: Which address of that instance to dial: `public`, or `private` from a machine on
    #: the network the instance is attached to, where traffic inside the region is free.
    cloud_sql_ip_type: Literal["public", "private"] = "public"
    #: Emitted SQL, for debugging a query nobody can explain.
    database_echo: bool = False
    #: Optional internal Zero pilot; tokens are scoped to read authorization only.
    zero_enabled: bool = False
    zero_signing_secret: SecretStr | None = None
    #: Signs the token that lets admins and devs open the public site's draft posts.
    blog_draft_signing_secret: SecretStr | None = None
    #: Where the API pushes the landing's counts (one KV key); all three, or no push.
    landing_kv_account_id: str = ""
    landing_kv_namespace_id: str = ""
    landing_kv_token: SecretStr | None = Field(default=None, exclude=True)
    #: Pool sizing is deliberately small: the API is IO-bound on Postgres and a
    #: large pool on a laptop mostly buys connection-limit errors.
    database_pool_size: int = 10
    database_max_overflow: int = 5

    def required_database_url(self) -> str:
        """The configured DSN, or a refusal that says how to configure one."""
        if not self.database_url:
            raise DatabaseNotConfigured(
                "GE_API_DATABASE_URL is not set and there is no default database. "
                "Development runs on Cloud SQL from the checkout's .env: the runtime "
                "IAM user's URL plus GE_API_CLOUD_SQL_INSTANCE, or export them "
                "(okf/runbooks/cloud-sql-database-cutover.md). "
                "Tests set their own through GE_API_TEST_DATABASE_URL."
            )
        return self.database_url

    #: Retained harness versions and compressed archive bytes per owner.
    harness_max_versions: int = Field(default=10, gt=0)
    harness_max_bytes: int = Field(default=1024**3, gt=0)

    # --- service ----------------------------------------------------------
    #: Bumped when the OpenAPI contract changes, since the frontend generates
    #: its types from it.
    version: str = "0.1.0"
    cors_origins: list[str] = ["http://localhost:3000"]
    #: Cap on how many rows any list endpoint will return, whatever the caller
    #: asks for. An unbounded list endpoint is a denial of service with good
    #: intentions. 500 by principal request (2026-08-26): the benchmark task
    #: view offers up to 500 per page, and a silently clamped 500 would lie.
    max_page_size: int = 500
    #: Beast-local checkout roots. They are control-plane configuration, never
    #: persisted in a definition, workflow argument, manifest, or API response.
    dataset_catalog_root: Path = Path.home() / "HDD14TB/datasets/harbor-datasets"
    dataset_envelope_root: Path = Path.home() / "HDD14TB/envelopes"
    #: The folder holding the MCP server catalogue's `index.tsv`, which
    #: `ge-ingest mcp-catalog-sync` reads; unset, the command needs `--root`.
    mcp_catalog_index_root: Path | None = None
    #: Where `HarborDatasetImporter` materialises its per-import snapshot copy of
    #: every task tree. Defaults next to the envelopes on the same big disk:
    #: `tempfile.mkdtemp()`'s default lands on /tmp, a 62 GiB user-quota'd tmpfs
    #: on Beast, and a dataset whose tasks share large blobs (apex-agents-v1.1:
    #: 60 GB logical over 7.9 GB unique) is copied out in full there and dies
    #: with EDQUOT (2026-09-10).
    dataset_import_snapshot_parent: Path = (
        Path.home() / "HDD14TB/envelopes/.import-snapshots"
    )
    #: Allow registered imports to reuse verified objects from a pinned predecessor.
    dataset_reuse_predecessor: bool = Field(default=False, exclude=True)
    #: Hidden (`GE_API_DATASET_MAX_TASK_BYTES`): per-task byte limit for dataset
    #: admission and import; the default is the narrowest, 8 GiB.
    dataset_max_task_bytes: int = Field(
        default=DEFAULT_MAX_TASK_BYTES, gt=0, exclude=True
    )
    #: Dedicated catalog-classification credential; never serialized or reused by jobs.
    taxonomy_openrouter_api_key: SecretStr | None = Field(default=None, exclude=True)
    #: Set both to classify through our gateway on a saved key instead of the key above:
    #: its `https://<gateway>/k/<saved key name>` address and its owner's SE key.
    taxonomy_gateway_url: str | None = Field(default=None, exclude=True)
    taxonomy_gateway_key: SecretStr | None = Field(default=None, exclude=True)
    #: Jev primary-confidence bar; below it a task falls back. Floored at 0.75.
    taxonomy_primary_confidence_bar: float = Field(
        default=TAXONOMY_CONFIDENCE_BAR, ge=TAXONOMY_CONFIDENCE_BAR, le=1, exclude=True
    )
    #: Hidden. `none` (default) keeps Jev's own best guess; else CLIs or paid calls.
    taxonomy_fallback_transport: Literal["none", "openrouter", "subscription"] = Field(
        default="none", exclude=True
    )
    #: Subscription CLI failover order: comma-separated `<cli>/<model>[:<effort>]`.
    taxonomy_subscription_fallback_routes: str = Field(
        default=SUBSCRIPTION_ROUTES_DEFAULT, exclude=True
    )
    #: Concurrent subscription CLI calls, and the time limit of each.
    taxonomy_subscription_max_concurrency: int = Field(
        default=2, ge=1, le=8, exclude=True
    )
    taxonomy_subscription_timeout_seconds: float = Field(
        default=180.0, gt=0, le=900, exclude=True
    )
    #: Bound on concurrent OpenRouter classification requests across both routes.
    taxonomy_openrouter_max_in_flight: int = Field(default=4, ge=1, le=16, exclude=True)
    #: Optional override for retained CLI originals; defaults to existing storage.
    #: Agent access is determined by sandbox mounts and injected credentials.
    protected_evidence_storage: StorageSettings | None = None
    #: Bound each CLI-imported trial snapshot staged for upload.
    trial_artifact_snapshot_max_bytes: int = Field(default=2 * 1024**3, gt=0)
    trial_artifact_snapshot_max_files: int = Field(default=100_000, gt=0)
    #: Cap on the host's materialised task bundles (`Settings.bundle_root`).
    bundle_cache_max_bytes: int = Field(default=16 * 1024**3, gt=0)
    bundle_cache_max_files: int = Field(default=500_000, gt=0)
    #: The WorkOS key People invites with; the deletion reconcile reads it too.
    workos_api_key: SecretStr | None = Field(
        default=None, validation_alias="WORKOS_API_KEY", exclude=True
    )
    #: The WorkOS webhook's signing secret; unset, `/workos/webhook` answers 404.
    workos_webhook_secret: SecretStr | None = Field(
        default=None, validation_alias="WORKOS_WEBHOOK_SECRET", exclude=True
    )
    #: The Slack app's signing secret; unset, `/plugin-events/slack` answers 404.
    slack_signing_secret: SecretStr | None = Field(default=None, exclude=True)
    stripe_secret_key: SecretStr | None = Field(default=None, exclude=True)
    stripe_webhook_secret: SecretStr | None = Field(default=None, exclude=True)
    web_origin: str = ""
    #: The GitHub App (`GE_API_GITHUB_APP_*`); repo sources are off when unset.
    github_app_id: int | None = None
    github_app_slug: str | None = None
    github_app_client_id: str | None = None
    github_app_client_secret: SecretStr | None = Field(default=None, exclude=True)
    #: The App's PEM key; an env file holds it on one line with `\n` escapes.
    github_app_private_key: SecretStr | None = Field(default=None, exclude=True)
    #: The repo-sources App's webhook secret; unset, its route answers 404.
    repo_sources_webhook_secret: SecretStr | None = Field(
        default=None,
        validation_alias="GE_API_GITHUB_APP_WEBHOOK_SECRET",
        exclude=True,
    )
    #: The Google accounts the refinement service and its jobs call from (ADR-0086);
    #: with either or `web_origin` empty, `/internal/refinement` answers 404.
    refinement_service_account: str = ""
    refinement_job_account: str = ""

    @model_validator(mode="after")
    def refinement_accounts_differ(self) -> ApiSettings:
        """Refuse one account for both: the service could do only what a job may."""
        if self.refinement_service_account == self.refinement_job_account != "":
            raise ValueError(
                "GE_API_REFINEMENT_SERVICE_ACCOUNT and GE_API_REFINEMENT_JOB_ACCOUNT "
                "name the same account; each needs its own"
            )
        return self

    #: The review runners' own GitHub App (`GE_API_REVIEW_RUNNERS_*`); with any of
    #: these five unset, `/github/review-runners` answers 404.
    review_runners_app_id: int | None = None
    review_runners_private_key: SecretStr | None = Field(default=None, exclude=True)
    review_runners_webhook_secret: SecretStr | None = Field(default=None, exclude=True)
    #: The runner image by digest, and the account its Batch VM runs as.
    review_runners_image: str | None = None
    review_runners_service_account: str | None = None
    #: The runner VM's machine type.
    review_runners_machine_type: str = "e2-medium"
    #: How often the deletion reconcile runs; People calls the sync stale after three.
    identity_sync_interval_seconds: int = Field(default=300, gt=0)
    #: The refinement service's address (ADR-0086); empty, a workflow shows no
    #: refinement, and its records and the link to a repository (ADR-0088) answer 404.
    refinement_service_url: str = ""
    #: The audience Google's token for that service is made for; empty sends no token,
    #: which is how a local service runs.
    refinement_service_audience: str = ""
    #: The Ed25519 PEM key the app signs each call's claim with (`refinement_claim`).
    refinement_claim_private_key: SecretStr | None = Field(default=None, exclude=True)
    #: The billing export table (`project.dataset.table`) a month close totals the
    #: invoice from; empty refuses closes saying so.
    billing_export_table: str = ""
    #: `GE_API_CATALOG_KEYS__ANTHROPIC`, `_OPENAI`, `_GOOGLE` (191): the
    #: operator's platform-wide enumeration keys, never a launch credential.
    catalog_keys: dict[CredentialProvider, SecretStr] = Field(
        default_factory=dict,
        exclude=True,
    )

    @field_validator(
        "github_app_private_key",
        "refinement_claim_private_key",
        "review_runners_private_key",
        mode="before",
    )
    @classmethod
    def _unescape_pem(cls, value: object) -> object:
        """Restore the newlines an env file's one-line `\n` escapes stand for."""
        return value.replace("\\n", "\n") if isinstance(value, str) else value

    @field_validator("taxonomy_subscription_fallback_routes", mode="after")
    @classmethod
    def _valid_subscription_routes(cls, value: str) -> str:
        parse_subscription_routes(value)
        return value

    @field_validator("catalog_keys", mode="after")
    @classmethod
    def catalog_keys_drop_empty_values(
        cls, value: dict[CredentialProvider, SecretStr]
    ) -> dict[CredentialProvider, SecretStr]:
        """192: `GE_API_CATALOG_KEYS__ANTHROPIC=` (empty) means no key, not one."""
        return {
            provider: secret
            for provider, secret in value.items()
            if secret.get_secret_value()
        }

    #: Where dataset images are built and pushed from (ticket 312): an ssh host
    #: with docker, the catalog and gcloud auth; None means this machine.
    image_build_host: str | None = None
    #: Registry path images are pushed to; None derives it from the runner image.
    image_registry: str | None = None
    #: Verify a mapped image is still live in the registry at submit (179):
    #: refuses a stale row instead of dying mid-trial. Fail-open; off by default.
    image_liveness_check: bool = False
    #: Run that probe on the dataset queue's worker (the build host) instead of
    #: here: for a host with neither docker nor ssh to the build host.
    image_liveness_via_dataset_queue: bool = False
    #: Model discovery is credential-path-specific. A model proven for an
    #: OpenAI API key must never be advertised for OpenAI OAuth (or another
    #: provider) merely because the agent name overlaps.
    credential_model_catalogs: list[CredentialModelCatalog] = Field(
        default_factory=_default_credential_model_catalogs
    )
    #: `GE_API_CATALOG_REFRESH_SECONDS`: the `fresh_until` a direct-API model list
    #: is stamped with (2026-09-30); no process reuses a list for that long.
    catalog_refresh_seconds: int = Field(default=MODEL_LIST_REFRESH_SECONDS, gt=0)

    @model_validator(mode="after")
    def credential_model_catalog_keys_are_unique(self) -> ApiSettings:
        keys = [
            (catalog.provider, catalog.kind)
            for catalog in self.credential_model_catalogs
        ]
        if len(keys) != len(set(keys)):
            raise ValueError(
                "credential model catalog provider/kind keys must be unique"
            )
        return self

    #: Pre-flight spend estimate for one validity gate run when the caller does
    #: not supply one, in USD. A gate is two trials: nop needs no judge at all
    #: and oracle needs one only if the task's verifier calls one, so the real
    #: figure is task-shaped and this is a placeholder with a job to do -- it
    #: keeps `check_ceiling` from being handed 0.0, which always allows and
    #: would make the §5.5 refusal ceremonial. Replace it with a measured
    #: number once 015 has run the gate against a real apex task.
    gate_estimated_usd: float = 0.25
    gate_quality_estimated_usd: float = 0.25
    #: Deliberately crude pre-flight estimate for an ordinary Harbor trial.
    #: Until 110 provides historical task/model observations, the only honest
    #: inputs available before launch are fan-out and an explicit token/rate
    #: assumption. Both are configurable so replacing the assumption is a
    #: settings change, not another submission contract.
    job_estimated_tokens_per_trial: int = Field(default=100_000, gt=0)
    job_blended_usd_per_million_tokens: float = Field(default=15.0, gt=0)


def resolved_catalog_keys(settings: ApiSettings) -> dict[CredentialProvider, str]:
    """Unwrap `catalog_keys` for the one caller allowed to hold it in the
    clear: the catalog fetcher itself (191)."""
    return {
        provider: secret.get_secret_value()
        for provider, secret in settings.catalog_keys.items()
    }


@lru_cache(maxsize=1)
def get_api_settings() -> ApiSettings:
    """Process-wide API settings. Call `.cache_clear()` in tests."""
    return ApiSettings()
