"""API configuration.

`ge_core.Settings` owns every *port* setting -- storage backend, identity
backend, runner environment, queue, meter. This class owns only what is specific
to running an HTTP service in front of them: a database URL and CORS.

Keeping them separate matters because the worker reads the same `ge_core`
settings and none of these. Folding a database URL into `ge_core.Settings` would
put a service concern into the shared contracts package and make every consumer
of the ports carry it.

Defaults point at a natively-installed Postgres on `localhost:5432` and at
filesystem blob storage, so a fresh checkout runs with no environment set at
all. We deliberately ship no compose file: Docker's job here is running Harbor
task containers, not standing up a second database beside the one the machine
already has.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ge_core.models.credential import CredentialKind, CredentialProvider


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
    """Models supported by the credential paths this release materialises."""
    openai = ["openai/gpt-5.4-mini", "openai/gpt-5.4"]
    anthropic = ["anthropic/claude-sonnet-4-6"]
    return [
        CredentialModelCatalog(
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            choices=list(openai),
        ),
        CredentialModelCatalog(
            provider=CredentialProvider.OPENAI,
            kind=CredentialKind.API_KEY,
            choices=list(openai),
        ),
        CredentialModelCatalog(
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            choices=list(anthropic),
        ),
        CredentialModelCatalog(
            provider=CredentialProvider.ANTHROPIC,
            kind=CredentialKind.API_KEY,
            choices=list(anthropic),
        ),
        CredentialModelCatalog(
            provider=CredentialProvider.GOOGLE,
            kind=CredentialKind.API_KEY,
            choices=["google/gemini-2.5-pro"],
        ),
        # `antigravity-cli` requires a `provider/model` name and then discards
        # the prefix, passing the tail to `agy --model`. `antigravity/` is the
        # honest prefix: Antigravity is what serves these, and not all of them
        # are Google's own models.
        #
        # **Measured from `agy models` against a real authenticated account,
        # not guessed.** The first version of this list guessed
        # `gemini-3-pro`/`gemini-3-flash` and a live trial died on
        # `invalid model selection ... not recognized as a known model`, having
        # authenticated far enough for agy to print the real list. Reasoning
        # effort is baked into the slug rather than passed as `--effort`, which
        # is why Pro offers high/low and Flash offers high/medium/low --
        # exactly the asymmetry `_validate_reasoning_effort` encodes
        # (`_FLASH_ONLY_REASONING_EFFORTS = {"medium"}`).
        #
        # Antigravity also serves `claude-sonnet-4-6`,
        # `claude-opus-4-6-thinking`, and `gpt-oss-120b-medium`. They are
        # deliberately not offered: driving a third party's model through this
        # subscription is a licensing posture nobody here has researched, and
        # this file's standing rule is that an unresearched pair is refused
        # rather than guessed (see `env_for`'s Gemini branch).
        CredentialModelCatalog(
            provider=CredentialProvider.ANTIGRAVITY,
            kind=CredentialKind.OAUTH_SUBSCRIPTION,
            choices=[
                "antigravity/gemini-3.1-pro-high",
                "antigravity/gemini-3.1-pro-low",
                "antigravity/gemini-3.7-flash-high",
                "antigravity/gemini-3.7-flash-medium",
                "antigravity/gemini-3.7-flash-low",
                "antigravity/gemini-3.6-flash-high",
                "antigravity/gemini-3.6-flash-medium",
                "antigravity/gemini-3.6-flash-low",
                "antigravity/gemini-3.5-flash-high",
                "antigravity/gemini-3.5-flash-medium",
                "antigravity/gemini-3.5-flash-low",
            ],
        ),
    ]


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GE_API_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    #: asyncpg DSN pointing at a natively-installed Postgres on the default
    #: port. We do not ship a compose file: Docker is reserved for running
    #: Harbor task containers, and standing up a second Postgres beside the one
    #: already on the machine only creates a port clash and a second thing to
    #: keep migrated. Override with `GE_API_DATABASE_URL` for any other host.
    database_url: str = "postgresql+asyncpg://ge:ge@localhost:5432/ge"
    #: Emitted SQL, for debugging a query nobody can explain.
    database_echo: bool = False
    #: Pool sizing is deliberately small: the API is IO-bound on Postgres and a
    #: large pool on a laptop mostly buys connection-limit errors.
    database_pool_size: int = 10
    database_max_overflow: int = 5

    # --- service ----------------------------------------------------------
    title: str = "general-environments API"
    #: Bumped when the OpenAPI contract changes, since the frontend generates
    #: its types from it.
    version: str = "0.1.0"
    cors_origins: list[str] = ["http://localhost:3000"]
    #: Cap on how many rows any list endpoint will return, whatever the caller
    #: asks for. An unbounded list endpoint is a denial of service with good
    #: intentions.
    max_page_size: int = 200
    #: Model discovery is credential-path-specific. A model proven for an
    #: OpenAI API key must never be advertised for OpenAI OAuth (or another
    #: provider) merely because the agent name overlaps.
    credential_model_catalogs: list[CredentialModelCatalog] = Field(
        default_factory=_default_credential_model_catalogs
    )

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


@lru_cache(maxsize=1)
def get_api_settings() -> ApiSettings:
    """Process-wide API settings. Call `.cache_clear()` in tests."""
    return ApiSettings()
