"""The credential vault's rules (SPEC 5.3c, 8.4j, R14/R24/R27).

Five operations, and every one of them is written here rather than in the
router because two callers need them: the HTTP surface a contributor uses and
the CLI import that seeds the vault from credentials already on disk. A rule
implemented in a route is a rule the CLI gets to disagree with.

**The one-way property, stated as code.** `register` takes a secret and returns
metadata. There is no `get_secret(credential_id)` for the API to call, because
there is no reason for the API layer to hold one -- `resolve_for_run` goes
straight from a credential to `CredentialMaterial`, which is a thing you can
inject but not read back, and it is called by the run path rather than by a
route. The absence of a read path is the design; a `GET` that returned a secret
would be one refactor away from rendering into a screenshot.

**Refusals happen before the write, in this order:** scrubber floor, then
duplicate, then storage. The scrubber floor is first because it is the one that
protects something other than the user -- a too-short credential corrupts every
artifact of every run it touches, not just the run that used it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any, cast
from uuid import UUID, uuid4
from weakref import WeakSet

import httpx
import sqlalchemy as sa
from pydantic import SecretStr, TypeAdapter
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.orm.attributes import set_committed_value

from ge_api.adapters.harbor_roster import (
    AgentCredentialMappingUnavailable,
    credential_requirement_for_agent,
    native_agent_definitions,
)
from ge_api.analysis_targets import AnalysisStatus
from ge_api.db.session import POOL_WAIT_SECONDS, wake_dispatcher_on_commit
from ge_api.db.tables import (
    Analysis,
    CredentialRenewal,
    GatewayLoginModel,
    JobGatewayRoute,
    JobLogRedactionContext,
    JobSubmission,
    ModelEndpoint,
    PluginRunGatewayRoute,
    RefinementJobRole,
    RefinementRound,
    UserCredential,
    WorkflowDatabase,
)
from ge_api.db.tables.credentials import UserTailnet
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.services.access_looks import live_chats, mark_access_looks, runs_spending
from ge_api.services.api_proxy import (
    ProxyUse,
    proxy_address,
    proxy_key,
    proxy_material,
    store_proxy_catalog,
)
from ge_api.services.gateway_cleanup import (
    discard_secret,
    end_refinement_routes,
    request_gateway_cleanup,
    start_gateway_cleanup,
)
from ge_api.services.gateway_cleanup_predicates import job_owned_role
from ge_api.services.last_used import stamp_last_used
from ge_api.services.tailnets import check_tailnet
from ge_api.services.user_cli_models import (
    UNVERSIONED,
    ListingGroup,
    forget_sign_in,
    listing_groups,
    listing_sign_in,
    record_listing,
    request_sign_in_listings,
)
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.job_env import judge_provider_for_selector
from ge_cli_core.models.model_providers import (
    gateway_only_credential_providers,
    litellm_byok_provider,
    own_key_gateway_providers,
    own_key_judge_row,
    serves_judge,
)
from ge_cli_core.scrubber import (
    CredentialTooShort,
    fingerprint,
    hint,
    require_credential_shape,
    without_stray_whitespace,
)
from ge_core.adapters.provider_http_catalogs import http_catalog_adapter
from ge_core.cli_listing import listing_provider_id, model_to_json
from ge_core.config import Settings
from ge_core.credentials.live_probe import (
    ProbeVerdict,
    probe_credential,
    require_header_safe_secret,
)
from ge_core.credentials.oauth_refresh import (
    REQUEST_TIMEOUT_SECONDS,
    SUBSCRIPTION_REFRESH,
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
    RefreshedAuth,
    SubscriptionRefresh,
)
from ge_core.credentials.usage import (
    ADMIN_KEY_PROVIDERS,
    SPEND_SINCE_READERS,
    StatedBalance,
)
from ge_core.harbor.provider_support import (
    credentialless_harnesses,
    launch_proxy_supported,
    offers_proxy,
    supports_proxy,
)
from ge_core.models.compute_providers import compute_credential_kinds
from ge_core.models.credential import (
    ADMIN_KEY_REASON,
    EXPIRY_WARNING_WINDOW,
    RUNNABLE_HEALTH,
    SIGN_IN_EXPIRY,
    CredentialHealth,
    CredentialKind,
    CredentialMaterial,
    CredentialNotMaterialisable,
    CredentialProvider,
    CredentialRole,
    CredentialShapeRejected,
    env_for,
    health_of,
    provider_display_name,
    reject_kind_without_a_path,
    reject_wrong_antigravity_token,
    reject_wrong_cursor_login,
    reject_wrong_grok_session,
    reject_wrong_muse_login,
    sign_in_is_file,
)
from ge_core.models.saved_key_routes import saved_key_name
from ge_core.models.service_providers import service_credential_kinds
from ge_core.models.start_env import LoginPart, SavedLogin, StartEnv, login_texts
from ge_core.models.task_secrets import TaskSecretProvider, provider_for_env
from ge_core.ports.gateway_route import GatewayRouteLifecycle
from ge_core.ports.model_gateway import (
    CatalogFreshness,
    CatalogUnavailableReason,
    FreshnessRequirement,
    ModelCatalog,
)
from ge_core.ports.runner import RunStatus
from ge_core.ports.secrets import (
    EnumerableSecretStore,
    ReservedSecretStore,
    SecretNotFound,
    SecretStore,
)
from ge_core.run_plugins import JUDGE_ROLE, role_route_id

logger = logging.getLogger(__name__)

__all__ = [
    "lock_secret_registry",
    "orphaned_secrets",
    "settings_secret_refs",
    "SPENDLESS_AGENTS",
    "CREDENTIAL_KIND_LABELS",
    "assert_usable_for_run",
    "candidate_credentials_for_agent",
    "CredentialPreflight",
    "CredentialConflict",
    "CredentialRolesConflict",
    "CredentialSelectionAmbiguous",
    "resolve_job_credentials",
    "resolve_gateway_api_key",
    "runnable_credentials_for_agent",
    "select_credentials_for_job",
    "credential_health",
    "store_credential_display",
    "unusable_reason",
    "CredentialForbidden",
    "CredentialNotFound",
    "CredentialUnusable",
    "CredentialValidationUnavailable",
    "list_credentials",
    "lock_credential_admission_scope",
    "current_secrets",
    "live_secrets",
    "preferred_credential",
    "publish_rotated_sign_in",
    "read_credential",
    "refresh_due_sign_ins",
    "refresh_lock_key",
    "refresh_subscription_credential_if_due",
    "reject_duplicate_credential",
    "register_credential",
    "rerun_credential",
    "validate_credential_material",
    "rename_credential",
    "replace_credential_secret",
    "set_default_credential",
    "resolve_for_run",
    "revoke_credential",
]


async def lock_credential_admission_scope(
    session: AsyncSession, *, credential_id: UUID, shared: bool = False
) -> None:
    """Serialize new funded routes with revocation's active-job snapshot; a launch
    takes it `shared`, so it waits for those but never for another launch."""
    scope = json.dumps(
        ["credential-admission", str(credential_id)], separators=(",", ":")
    )
    function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    await session.execute(
        sa.text(f"SELECT {function}(hashtextextended(:scope, 0))"),
        {"scope": scope},
    )


async def _validate_identity_credential(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    *,
    rejected_noun: str,
    http: httpx.AsyncClient | None,
) -> None:
    """Probe *provider*'s identity endpoint; 401/403 is unusable, else unavailable."""
    async with contextlib.AsyncExitStack() as stack:
        client = (
            http
            if http is not None
            else await stack.enter_async_context(httpx.AsyncClient())
        )
        result = await probe_credential(provider, kind, secret, http=client)
    if result is not None and result.verdict is ProbeVerdict.ACCEPTED:
        return
    name = provider_display_name(provider)
    if result is not None and result.verdict is ProbeVerdict.REJECTED:
        raise CredentialUnusable(f"{name} rejected this {rejected_noun}")
    raise CredentialValidationUnavailable(
        f"{name} validation is temporarily unavailable"
    )


async def _validate_compute_credential(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    *,
    http: httpx.AsyncClient | None,
) -> None:
    """Ask the compute provider whether this credential signs in."""
    await _validate_identity_credential(
        provider, kind, secret, rejected_noun="token", http=http
    )


async def _validate_service_credential(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    *,
    http: httpx.AsyncClient | None,
) -> None:
    """Ask the service provider whether this API key signs in."""
    await _validate_identity_credential(
        provider, kind, secret, rejected_noun="API key", http=http
    )


async def validate_credential_material(
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    store: SecretStore,
    *,
    http: httpx.AsyncClient | None = None,
) -> ModelCatalog | None:
    """Require a positive live verdict where registration mandates a probe:
    every gateway-only key lists its row's live catalog first (460) and returns it."""
    # Reviewed (PR 763): the save route looks up duplicates before taking the
    # per-user probe slot for every probed provider; that order predates compute
    # credentials and only a signed-in user flooding their own saves reaches it.
    # Reordering admission or rate-limiting saves is the owner's decision.
    compute_kinds = compute_credential_kinds(provider)
    if compute_kinds:
        # A kind outside the row is left to registration's own shape refusal.
        if kind in compute_kinds:
            await _validate_compute_credential(provider, kind, secret, http=http)
        return None
    service_kinds = service_credential_kinds(provider)
    if service_kinds:
        # A kind outside the row is left to registration's own shape refusal.
        if kind in service_kinds:
            await _validate_service_credential(provider, kind, secret, http=http)
        return None
    row = (
        litellm_byok_provider(provider)
        if provider in gateway_only_credential_providers()
        else None
    )
    adapter = http_catalog_adapter(row) if row is not None else None
    if row is None or adapter is None or kind is not CredentialKind.API_KEY:
        return None
    catalog = await adapter(
        row, store, transport=http, platform_key=secret
    ).list_models(None, FreshnessRequirement.ADMISSION_FRESH)
    if catalog.freshness is CatalogFreshness.FRESH and catalog.models:
        return catalog
    name = provider_display_name(provider)
    if catalog.reason in {
        CatalogUnavailableReason.CREDENTIAL_UNUSABLE,
        CatalogUnavailableReason.PLATFORM_KEY_UNUSABLE,
    }:
        raise CredentialUnusable(f"{name} rejected this API key")
    raise CredentialValidationUnavailable(
        f"{name} validation is temporarily unavailable"
    )


async def reject_duplicate_credential(
    session: AsyncSession,
    *,
    user_id: str,
    provider: CredentialProvider,
    secret: str,
    salt: str,
    excluding: UUID | None = None,
) -> str:
    """Return the fingerprint, refusing an already-active identical secret held
    by any row but `excluding` (the credential being edited)."""
    printed = fingerprint(secret, salt=salt)
    query = sa.select(UserCredential).where(
        UserCredential.user_id == user_id,
        UserCredential.provider == provider,
        UserCredential.fingerprint == printed,
        UserCredential.revoked_at.is_(None),
    )
    if excluding is not None:
        query = query.where(UserCredential.credential_id != excluding)
    existing = await session.scalar(query)
    if existing is not None:
        raise CredentialConflict(
            f"this {provider.value} credential is already registered as "
            f"{existing.label!r}; revoke it first to replace it"
        )
    return printed


#: Harbor agents that spend nothing themselves.
#:
#: They are the *only* agents the single-credential fallback may serve, and the
#: allowlist is why. An unmapped agent -- `gemini-cli`, `aider`, anything 102
#: adds -- is one we cannot place, and handing it "the user's only credential"
#: would attach an Anthropic OAuth token to a Gemini run: the agent
#: authenticates off something else entirely while `cost_attribution` records
#: `byo_oauth`, which is wrong in the direction that decides delivery
#: eligibility. Unknown must remain unattributed, not be guessed as platform.
#:
#: These two earn the exception because their spend is the *verifier's* -- the
#: gate's oracle rung invokes the rubric's judge -- and no agent name can
#: identify whose credential that should be.
SPENDLESS_AGENTS = credentialless_harnesses()

#: The word a person reads for each kind of key a run can use.
CREDENTIAL_KIND_LABELS = {
    CredentialKind.OAUTH_SUBSCRIPTION: "subscription",
    CredentialKind.API_KEY: "API key",
    CredentialKind.API_PROXY: "API proxy",
}

#: Every durable column that may hold a secret ref; GC keeps what these name.
_SECRET_REFERENCE_COLUMNS = (
    UserTailnet.secret_ref,
    UserCredential.secret_ref,
    JobGatewayRoute.secret_ref,
    JobGatewayRoute.judge_secret_ref,
    PluginRunGatewayRoute.secret_ref,
    JobLogRedactionContext.secret_ref,
    ModelEndpoint.connector_secret_ref,
    ModelEndpoint.upstream_key_secret_ref,
    WorkflowDatabase.secret_ref,
)
#: Columns that copy a reference another column owns; a migration moves them too.
_SECRET_REFERENCE_COPIES = (
    JobGatewayRoute.credential_secret_ref,
    PluginRunGatewayRoute.credential_secret_ref,
    GatewayLoginModel.credential_secret_ref,
    RefinementJobRole.secret_ref,
    RefinementRound.linear_secret_ref,
)
#: Set once a row's material exists; until then its reference names nothing yet.
_SECRET_OWNER_WRITTEN = {
    PluginRunGatewayRoute.__tablename__: PluginRunGatewayRoute.minted_at,
}
#: Set when a row's material was destroyed on purpose; its reference stays behind.
#: Every table above has an entry, null for one whose rows are deleted instead.
_SECRET_OWNER_RETIRED: dict[str, sa.SQLColumnExpression[Any]] = {
    UserTailnet.__tablename__: UserTailnet.revoked_at,
    UserCredential.__tablename__: UserCredential.revoked_at,
    JobGatewayRoute.__tablename__: JobGatewayRoute.released_at,
    PluginRunGatewayRoute.__tablename__: PluginRunGatewayRoute.released_at,
    JobLogRedactionContext.__tablename__: JobLogRedactionContext.purged_at,
    ModelEndpoint.__tablename__: ModelEndpoint.revoked_at,
    WorkflowDatabase.__tablename__: sa.null(),
}
#: Rows whose marker a resumed conversation clears again; the sweep keeps their refs.
# Review finding shown invalid (Code rule 3): a row per table, like the registries
# above, not a special case; the migration reads `_SECRET_OWNER_RETIRED` as it is, so
# this sweep-only fact keeps its own row.
_SECRET_OWNER_REVIVABLE = frozenset({PluginRunGatewayRoute.__tablename__})
_SECRET_REGISTRY_LOCK = "ge:secret-reference-registry"
#: Refs only settings hold, which no column names; the orphan sweep keeps them.
#: Empty since the Batch worker key was retired (OQ4): its vault copy is now an orphan.
_SETTINGS_SECRET_REFS: tuple[Callable[[Settings], str | None], ...] = ()


def secret_reference_attributes(table: type[Any]) -> tuple[str, ...]:
    """Return attribute names in `_SECRET_REFERENCE_COLUMNS` owned by *table*."""
    return tuple(
        column.key for column in _SECRET_REFERENCE_COLUMNS if column.class_ is table
    )


def settings_secret_refs(settings: Settings) -> frozenset[str]:
    """Every vault ref a setting names, for the sweep's `keep`."""
    return frozenset(ref for read in _SETTINGS_SECRET_REFS if (ref := read(settings)))


def _secret_hex(ref: str) -> str:
    """A ref's backend-free identity: migration moves `file:<hex>` to `kms:<hex>`."""
    return ref.split(":", 1)[-1]


async def lock_secret_registry(session: AsyncSession) -> None:
    """Serialize material creation, saved-key names and orphan scans to commit."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": _SECRET_REGISTRY_LOCK},
    )


class CredentialNotFound(Exception):
    """No such credential."""


class CredentialForbidden(Exception):
    """The caller may not touch this credential.

    **Admin does not imply access here, and that is a deliberate exception to
    `deps.require_capability`'s admin-implies-everything rule.** Everywhere
    else in this codebase an admin bypass is the right default: it prevents a
    role list somebody forgot to extend from producing a page admins cannot
    open. This resource is the one place where the failure mode runs the other
    way. A contributor's OAuth token is *their* subscription, billed to their
    card, and "an admin could read it" is a sentence that has to be false for
    BYO to be something anyone sane opts into. So the scope check below is on
    `user_id` equality with no `is_admin` branch, and adding one would be a
    security change wearing a convenience change's clothing.
    """


class CredentialConflict(Exception):
    """This credential is already registered and live."""


class CredentialRolesConflict(Exception):
    """Legacy error retained for callers compiled against the old API.

    Agent and judge credentials no longer share an environment, so current
    selection and resolution cannot raise this. Removing the public symbol in
    the same security fix would turn a safe transport change into an unrelated
    compatibility break.
    """


class CredentialSelectionAmbiguous(Exception):
    """More than one stored credential could satisfy this run.

    Refused rather than resolved by any rule this code could invent -- "newest
    wins" or "first by id" would silently bill a run to a credential the
    submitter did not choose, and they would find out from an invoice. The
    message names the candidates so the caller can pass an explicit
    `credential_id`.
    """


class CredentialUnusable(Exception):
    """The credential exists but cannot be used for this run.

    Revoked, expired, material missing, or a provider/kind pair we have no
    verified env mapping for. One type with a specific message rather than four
    types, because every caller does the same thing with it -- refuse the run
    and show the reason -- and the reason is what differs.
    """


class CredentialValidationUnavailable(Exception):
    """A mandatory provider validation could not reach an authoritative result."""


def preferred_credential(
    candidates: Sequence[UserCredential],
) -> UserCredential | None:
    """Choose one designated default, then the sole candidate, or refuse."""
    defaults = [credential for credential in candidates if credential.is_default]
    if len(defaults) == 1:
        return defaults[0]
    if not defaults and len(candidates) == 1:
        return candidates[0]
    return None


def credential_requirements_for_agents(
    agents: Sequence[str],
) -> list[tuple[CredentialProvider, frozenset[CredentialKind]] | None]:
    """Resolve one roster snapshot into requirements for every named agent."""
    if not agents:
        return []
    definitions = {item.name: item for item in native_agent_definitions()}
    requirements: list[tuple[CredentialProvider, frozenset[CredentialKind]] | None] = []
    for agent in agents:
        try:
            requirements.append(
                credential_requirement_for_agent(agent, definitions=definitions)
            )
        except AgentCredentialMappingUnavailable as exc:
            raise CredentialUnusable(str(exc)) from exc
    return requirements


def credential_health(
    credential: UserCredential, *, now: datetime | None = None
) -> CredentialHealth:
    """This credential's health, derived from the row.

    A thin adapter over `ge_core`'s `health_of` so the API read model, the run
    path, and the CLI all ask the same question of the same function. Written
    once here rather than three times, because a settings page that says
    "valid" while the run path says "expired" is worse than either answer.
    """
    return health_of(
        credential.provider,
        credential.kind,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
        now=now,
    )


def store_credential_display(
    credential: UserCredential, *, now: datetime | None = None
) -> None:
    """Store current display health and the next boundary that changes that health."""
    moment = now or datetime.now(UTC)
    health = credential_health(credential, now=moment)
    credential.display_health = health
    credential.display_unusable_reason = (
        None if health in RUNNABLE_HEALTH else unusable_reason(credential, health)
    )
    credential.display_next_at = None
    if credential.expires_at is not None and credential.expires_at > moment:
        boundaries = [credential.expires_at]
        if credential.expires_at - moment > EXPIRY_WARNING_WINDOW:
            boundaries.insert(0, credential.expires_at - EXPIRY_WARNING_WINDOW)
        for boundary in boundaries:
            if credential_health(credential, now=boundary) != health:
                credential.display_next_at = boundary
                break
    credential.display_generation = uuid4()


def _starts_machines(credential: UserCredential) -> bool:
    """Whether this row is a compute credential, which no agent or judge role
    may be given: `env_for` has no path for it."""
    return bool(compute_credential_kinds(credential.provider))


def _is_service_credential(credential: UserCredential) -> bool:
    """Whether this row is a service credential, never used for models or defaults."""
    return bool(service_credential_kinds(credential.provider))


def _is_non_model_credential(credential: UserCredential) -> bool:
    """Whether this row is a compute or service credential, never a model login."""
    return _starts_machines(credential) or _is_service_credential(credential)


async def _assert_live(
    session: AsyncSession, *, credential_id: UUID, user_id: str
) -> UserCredential:
    """Ownership and health only, from the row: all that designating a default
    needs, so a compute credential passes."""
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    health = credential_health(credential)
    if health not in RUNNABLE_HEALTH:
        raise CredentialUnusable(unusable_reason(credential, health))
    return credential


async def assert_usable_for_run(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    role: CredentialRole = CredentialRole.AGENT,
    task_default_judge: bool = False,
) -> UserCredential:
    """Ownership, health, not a compute credential and, as judge, a pairing a judge row
    takes, read from the row alone; `task_default_judge` means no judge selector."""
    credential = await _assert_live(
        session, credential_id=credential_id, user_id=user_id
    )
    if _starts_machines(credential):
        raise CredentialUnusable(
            f"credential {credential.label!r} is a compute credential: it starts "
            "a run's machines and cannot run an agent or judge"
        )
    if _is_service_credential(credential):
        raise CredentialUnusable(
            f"credential {credential.label!r} is a service credential: it "
            "authenticates an external service and cannot run an agent or judge"
        )
    if role is CredentialRole.JUDGE and not serves_judge(
        credential.provider, credential.kind, task_default=task_default_judge
    ):
        if serves_judge(credential.provider, credential.kind, task_default=True):
            raise CredentialUnusable(
                f"{credential.provider.value} credentials can judge only when the "
                "job names no judge selector; pick a judge-capable credential or "
                "start a new run without REWARDKIT_JUDGE"
            )
        raise CredentialUnusable(
            f"{credential.provider.value} credentials cannot judge this run; "
            "pick a judge-capable credential"
        )
    return credential


#: Refusal when a raw judge credential is requested for an unowned unreviewed task.
RAW_JUDGE_CREDENTIAL_REFUSAL = (
    "raw CLI sign-in, direct API key, and public CLI proxy judge credentials can "
    "only grade tasks you own, review-accepted tasks, or curated benchmarks; "
    "use a gateway/BYOK API judge or a private CLI proxy instead"
)


def is_raw_judge_credential(
    credential: UserCredential, judge_selector: str | None
) -> bool:
    """Whether *credential* with *judge_selector* puts raw material in verifier_env.
    Private Tailscale proxies and gateway-routed API keys stay off the container."""
    if credential.kind is CredentialKind.API_PROXY:
        return not credential.tailnet_id
    if credential.kind in GATEWAY_KINDS:
        return bool(judge_selector) and own_key_judge_row(judge_selector or "") is None
    return True


def raw_judge_credential_refusal(
    credential: UserCredential, judge_selector: str | None, *, admitted: bool
) -> str | None:
    """Refusal text when *credential* would expose raw material on an untrusted task."""
    if not admitted and is_raw_judge_credential(credential, judge_selector):
        return RAW_JUDGE_CREDENTIAL_REFUSAL
    return None


#: Provider/kind pairs whose stored material the platform can refresh itself.
REFRESHABLE = frozenset(SUBSCRIPTION_REFRESH)


def refreshable_sign_in() -> sa.ColumnElement[bool]:
    """Match a sign-in that each launch refreshes; past `expires_at` it reads
    EXPIRING_SOON, not EXPIRED, so its expiry arms no deadline."""
    return sa.or_(
        *(
            sa.and_(UserCredential.provider == provider, UserCredential.kind == kind)
            for provider, kind in REFRESHABLE
        )
    )


CREDENTIAL_RUN_SECONDS_CONFIG_KEY = "credential_run_seconds"
# Never queue a second nested checkout while its caller holds a request lease.
_PREFLIGHT_REFRESH_ADMITTED: WeakSet[AsyncEngine] = WeakSet()


def refresh_due(
    credential: UserCredential, *, within: timedelta, now: datetime
) -> bool:
    """Due when the access token expires inside `within` or its expiry is unknown."""
    if credential.revoked_at is not None:
        return False
    if (credential.provider, credential.kind) not in REFRESHABLE:
        return False
    return credential.expires_at is None or credential.expires_at <= now + within


@dataclass(frozen=True, repr=False)
class _StagedCredentialRefresh:
    credential_id: UUID
    user_id: str
    source_ref: str
    refreshed: RefreshedAuth


async def lock_credential_refresh(session: AsyncSession, credential_id: UUID) -> None:
    """Wait for this sign-in's refresh in flight, and hold off the next one until this
    transaction ends."""
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": refresh_lock_key(credential_id)},
    )


#: How long a claim stands when its process died: the provider's own limit, then the
#: longest a request waits for a connection to save the answer with, and the provider's
#: limit once more in reserve. The claim's own commit, the connection's first use and
#: the save's lock come on top of the two, and an answer that comes to them late is
#: thrown away, with the only token that still works.
RENEWAL_CLAIM = timedelta(seconds=2 * REQUEST_TIMEOUT_SECONDS + POOL_WAIT_SECONDS)


class RenewalBusy(Exception):
    """Another renewal of this sign-in is under way; ask again after `left`."""

    def __init__(self, left: timedelta) -> None:
        """Keep how long the other one's claim stands, or its provider may take."""
        super().__init__("another renewal of this sign-in is under way")
        self.left = left


async def renewal_left(session: AsyncSession, credential_id: UUID) -> timedelta | None:
    """How long the claim on this sign-in's renewal still stands; None without one."""
    # Not `now()`, which stands still in a transaction that renews several sign-ins.
    now = sa.func.clock_timestamp()
    found = (
        await session.execute(
            sa.select(CredentialRenewal.ends_at, now).where(
                CredentialRenewal.credential_id == credential_id,
                CredentialRenewal.ends_at > now,
            )
        )
    ).one_or_none()
    return found[0] - found[1] if found else None


async def claim_renewal(session: AsyncSession, credential_id: UUID) -> UUID:
    """Claim this sign-in's renewal, from the caller's commit on. `RenewalBusy` at once
    while another is under way or being saved."""
    # A refresh in flight holds this lock and writes no claim, and a save holds it past
    # its claim's time. Each looks for a claim under the lock, so one sees the other.
    key = sa.func.hashtextextended(refresh_lock_key(credential_id), 0)
    locked = await session.scalar(sa.select(sa.func.pg_try_advisory_xact_lock(key)))
    left = await renewal_left(session, credential_id)
    if left is None and not locked:
        # Whoever holds the lock wrote no end, so this is what one refresh may take.
        left = timedelta(seconds=REQUEST_TIMEOUT_SECONDS)
    if left is not None:
        raise RenewalBusy(left)
    claim_id = uuid4()
    claim = {"claim_id": claim_id, "ends_at": sa.func.clock_timestamp() + RENEWAL_CLAIM}
    await session.execute(
        insert(CredentialRenewal)
        .values(credential_id=credential_id, **claim)
        .on_conflict_do_update(
            index_elements=[CredentialRenewal.credential_id], set_=claim
        )
    )
    return claim_id


async def end_renewal(session: AsyncSession, claim_id: UUID) -> bool:
    """End this claim; False when it ran out and another renewal replaced it."""
    ended = await session.scalar(
        sa.delete(CredentialRenewal)
        .where(CredentialRenewal.claim_id == claim_id)
        .returning(CredentialRenewal.claim_id)
        .execution_options(synchronize_session=False)
    )
    return ended is not None


async def _stage_credential_refresh(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    http: httpx.AsyncClient | None,
    now: datetime | None,
    within: timedelta | None = None,
) -> _StagedCredentialRefresh | None:
    """Stage a due refresh while holding its transaction-scoped credential lock. While
    a refinement job's claim stands, nothing is staged and the lock is not kept."""
    async with session.begin_nested() as before:
        await lock_credential_refresh(session, credential_id)
        claimed = await renewal_left(session, credential_id) is not None
        if claimed:
            # The job's save waits for this lock with the one token that still works.
            # The caller's transaction may be long: a batch asks other providers in it.
            await before.rollback()
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    await session.refresh(credential)
    if (credential.provider, credential.kind) not in REFRESHABLE:
        raise CredentialUnusable("credential does not support refresh")
    if credential.revoked_at is not None:
        raise CredentialUnusable(unusable_reason(credential, CredentialHealth.REVOKED))
    if within is not None and not refresh_due(
        credential, within=within, now=now or datetime.now(UTC)
    ):
        return None
    if claimed:
        # The saved token is spent already; the claim's holder saves the next one.
        raise OAuthRefreshUnavailable("another renewal of this sign-in is under way")
    source_ref = credential.secret_ref
    try:
        blob = await store.get(source_ref)
    except SecretNotFound as exc:
        raise CredentialUnusable("credential material is unavailable") from exc
    row = SUBSCRIPTION_REFRESH[(credential.provider, credential.kind)]
    refreshed = await row.refresh(blob, http=http, now=now)
    return _StagedCredentialRefresh(credential_id, user_id, source_ref, refreshed)


async def _publish_credential_refresh(
    session: AsyncSession, store: SecretStore, staged: _StagedCredentialRefresh
) -> UserCredential:
    await lock_secret_registry(session)
    credential = await session.scalar(
        sa.select(UserCredential)
        .where(
            UserCredential.credential_id == staged.credential_id,
            UserCredential.user_id == staged.user_id,
            UserCredential.revoked_at.is_(None),
            UserCredential.secret_ref == staged.source_ref,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if credential is None:
        raise CredentialUnusable("credential changed or was revoked during refresh")
    credential.secret_ref = await store.put(staged.refreshed.blob)
    credential.expires_at = staged.refreshed.expires_at or _row_expiry(
        credential.provider, credential.kind, staged.refreshed.blob
    )
    store_credential_display(credential)
    # The login's gateway entries name a replaced token; the cleanup pass drops them.
    request_gateway_cleanup(session)
    discard_secret(session, staged.source_ref)
    await session.flush()
    return credential


async def refresh_subscription_credential(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> UserCredential:
    """Stage OAuth before registry publication; batches stage all credentials first."""
    staged = await _stage_credential_refresh(
        session, store, credential_id=credential_id, user_id=user_id, http=http, now=now
    )
    assert staged is not None
    return await _publish_credential_refresh(session, store, staged)


def refresh_lock_key(credential_id: UUID) -> str:
    """The advisory-lock key every refresher of this credential's token holds."""
    return f"ge:credential-refresh:{credential_id}"


async def refresh_subscription_credential_if_due(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    within: timedelta,
    http: httpx.AsyncClient | None = None,
) -> UserCredential | None:
    """Rotate the token when it expires inside `within`; None when it is not due.
    Holds the credential's refresh lock for the rest of the transaction, unless a
    refinement job is having the sign-in renewed."""
    staged = await _stage_credential_refresh(
        session,
        store,
        credential_id=credential_id,
        user_id=user_id,
        http=http,
        now=None,
        within=within,
    )
    if staged is None:
        return None
    return await _publish_credential_refresh(session, store, staged)


async def publish_rotated_sign_in(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    source_ref: str,
    blob: str,
) -> UserCredential:
    """Store a sign-in a CLI rotated while it ran from `source_ref`; refused when
    the credential was revoked or its secret replaced meanwhile."""
    staged = _StagedCredentialRefresh(
        credential_id,
        user_id,
        source_ref,
        # The publish reads the expiry with the credential's own row.
        RefreshedAuth(blob=blob, expires_at=None, refreshed_at=datetime.now(UTC)),
    )
    return await _publish_credential_refresh(session, store, staged)


def _row_expiry(
    provider: CredentialProvider, kind: CredentialKind, blob: str
) -> datetime | None:
    """The access token's expiry read by the pair's refresh row, else by its sign-in
    reader for a file the platform cannot refresh, or None."""
    row = SUBSCRIPTION_REFRESH.get((provider, kind))
    if row is not None:
        return row.expiry(blob)
    reader = SIGN_IN_EXPIRY.get((provider, kind))
    return reader(blob) if reader is not None else None


def run_lead(row: SubscriptionRefresh, run_seconds: float = 0.0) -> timedelta:
    """The token a run must start with: the run's declared duration (both phases'
    clocks, builds and overhead) plus the row's lead."""
    if not row.covers_run or not 0 < run_seconds < float("inf"):
        return row.preflight_lead
    return row.preflight_lead + timedelta(seconds=run_seconds)


def preflight_lead(credential: UserCredential, run_seconds: float = 0.0) -> timedelta:
    """How much token a run on this credential must start with."""
    row = SUBSCRIPTION_REFRESH[(credential.provider, credential.kind)]
    return run_lead(row, run_seconds)


def credential_live_for_selection(moment: datetime) -> sa.ColumnElement[bool]:
    """Expiry filter matching refreshable sign-in health for credential selection."""
    return sa.or_(
        UserCredential.expires_at.is_(None),
        UserCredential.expires_at > moment,
        *(
            sa.and_(UserCredential.provider == provider, UserCredential.kind == kind)
            for provider, kind in SUBSCRIPTION_REFRESH
        ),
    )


def _due_by_row(
    moment: datetime, lead: Callable[[SubscriptionRefresh], timedelta]
) -> sa.ColumnElement[bool]:
    """Refreshable credentials expiring within their own row's `lead`, or unknown."""
    return sa.or_(
        *(
            sa.and_(
                UserCredential.provider == provider,
                UserCredential.kind == kind,
                sa.or_(
                    UserCredential.expires_at.is_(None),
                    UserCredential.expires_at <= moment + lead(row),
                ),
            )
            for (provider, kind), row in SUBSCRIPTION_REFRESH.items()
        )
    )


async def preflight_refresh(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    credential_ids: Sequence[UUID | None],
    now: datetime | None = None,
    http: httpx.AsyncClient | None = None,
    run_seconds: float = 0.0,
) -> list[UUID]:
    """Before a run spends a VM, rotate any named refreshable credential that is
    expired or about to be. A provider that refuses the refresh token refuses
    the run: the access token would die mid-run, which is what this prevents."""
    named_ids = [value for value in credential_ids if value is not None]
    if not named_ids:
        return []
    moment = now or datetime.now(UTC)
    with session.no_autoflush:
        due_ids = list(
            await session.scalars(
                sa.select(UserCredential.credential_id).where(
                    UserCredential.credential_id.in_(named_ids),
                    UserCredential.user_id == user_id,
                    UserCredential.revoked_at.is_(None),
                    # Each row's own lead, so a token not yet due never takes the slot.
                    _due_by_row(moment, lambda row: run_lead(row, run_seconds)),
                )
            )
        )
    if not due_ids:
        return []
    bind = session.bind
    engine = bind if isinstance(bind, AsyncEngine) else bind.engine if bind else None
    # Check/add is atomic within the event loop. Borrowed connections share their
    # engine's admission budget while preserving the owner's savepoint semantics.
    if engine is not None:
        if engine in _PREFLIGHT_REFRESH_ADMITTED:
            raise CredentialUnusable(
                "credential refresh is busy; retry the submission shortly"
            )
        _PREFLIGHT_REFRESH_ADMITTED.add(engine)
    try:
        # Commit rotations independently of refused submissions.
        refreshed, refusal = await _committed_refresh_batch(
            session,
            store,
            dict.fromkeys(due_ids, user_id),
            now=now,
            http=http,
            run_seconds=run_seconds,
        )
    finally:
        if engine is not None:
            _PREFLIGHT_REFRESH_ADMITTED.discard(engine)
    with session.no_autoflush:
        for credential_id in refreshed:
            cached = session.identity_map.get(
                sa.orm.util.identity_key(UserCredential, credential_id)
            )
            if cached is not None:
                await session.refresh(cached)
    if refusal is not None:
        raise refusal
    return list(refreshed)


async def refresh_due_sign_ins(
    session: AsyncSession,
    store: SecretStore,
    owners: Mapping[UUID, str],
    *,
    now: datetime | None = None,
    http: httpx.AsyncClient | None = None,
    run_seconds: float = 0.0,
) -> dict[UUID, str]:
    """Rotate *owners*' due sign-ins (id to owner) in one batch committed on its own, so
    a later failure keeps them; then raises a refusal or returns each new secret ref."""
    # Outside `_PREFLIGHT_REFRESH_ADMITTED`: two launches in a worker would refuse each
    # other, so each waits on the refresh locks in id order instead.
    refreshed, refusal = await _committed_refresh_batch(
        session, store, owners, now=now, http=http, run_seconds=run_seconds
    )
    if refusal is not None:
        raise refusal
    return refreshed


async def _committed_refresh_batch(
    session: AsyncSession,
    store: SecretStore,
    owners: Mapping[UUID, str],
    *,
    now: datetime | None,
    http: httpx.AsyncClient | None,
    run_seconds: float = 0.0,
) -> tuple[dict[UUID, str], CredentialUnusable | None]:
    """`_preflight_refresh_batch` in its own transaction on *session*'s bind; a borrowed
    connection keeps its owner's transaction through a savepoint."""
    factory = async_sessionmaker(
        bind=session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with factory.begin() as refresh_session:
        return await _preflight_refresh_batch(
            refresh_session,
            store,
            owners=owners,
            now=now,
            http=http,
            run_seconds=run_seconds,
        )


async def _preflight_refresh_batch(
    session: AsyncSession,
    store: SecretStore,
    *,
    owners: Mapping[UUID, str],
    now: datetime | None,
    http: httpx.AsyncClient | None,
    run_seconds: float = 0.0,
) -> tuple[dict[UUID, str], CredentialUnusable | None]:
    """Refresh each due credential; return each rotated id's new ref and any refusal. A
    token is due when it ends before *run_seconds* plus its row's lead (`run_lead`)."""
    moment = now or datetime.now(UTC)
    refreshed: dict[UUID, str] = {}
    staged_refreshes: list[_StagedCredentialRefresh] = []
    refusal: CredentialUnusable | None = None
    for credential_id in sorted(owners):
        user_id = owners[credential_id]
        try:
            credential = await read_credential(
                session, credential_id=credential_id, user_id=user_id
            )
        except Exception:  # noqa: BLE001 -- ownership is the health check's refusal
            continue
        lead = preflight_lead(credential, run_seconds)
        if not refresh_due(credential, within=lead, now=moment):
            continue
        try:
            staged = await _stage_credential_refresh(
                session,
                store,
                credential_id=credential_id,
                user_id=user_id,
                http=http,
                now=moment,
                within=lead,
            )
            if staged is not None:
                staged_refreshes.append(staged)
        except OAuthRefreshRefused as exc:
            logger.warning(
                "credential %s refresh refused: %s; re-login required",
                credential_id,
                exc,
            )
            if credential.expires_at is not None:
                refusal = refusal or CredentialUnusable(
                    f"credential {credential.label!r} could not be refreshed "
                    f"before the run ({exc}); log in again and re-register it"
                )
                continue
            # Unknown expiry: nothing proves the token dies mid-run.
        except (OAuthRefreshUnavailable, CredentialUnusable) as exc:
            logger.warning("preflight refresh of %s skipped: %s", credential_id, exc)
            if credential.expires_at is not None and credential.expires_at <= moment:
                refusal = refusal or CredentialUnusable(
                    f"credential {credential.label!r} is expired and could not "
                    "be refreshed"
                )
    for staged in staged_refreshes:
        try:
            published = await _publish_credential_refresh(session, store, staged)
        except CredentialUnusable as exc:
            refusal = refusal or exc
        else:
            refreshed[staged.credential_id] = published.secret_ref
    return refreshed, refusal


async def preflight_probe(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    credential_ids: Sequence[UUID | None],
    now: datetime | None = None,
    http: httpx.AsyncClient | None = None,
    enabled: bool = True,
) -> list[UUID]:
    """Ask each provider whether the named material still works before a run
    spends a VM on it; a rejected credential is marked revoked and refused."""
    moment = now or datetime.now(UTC)
    probed: list[UUID] = []
    if not enabled:
        return probed
    async with contextlib.AsyncExitStack() as stack:
        client: httpx.AsyncClient = (
            http
            if http is not None
            else await stack.enter_async_context(httpx.AsyncClient())
        )
        for credential_id in dict.fromkeys(credential_ids):
            if credential_id is None:
                continue
            try:
                credential = await read_credential(
                    session, credential_id=credential_id, user_id=user_id
                )
                if credential.kind is CredentialKind.API_PROXY:
                    continue
                # Review (a refreshed sign-in skips its probe) does not hold: no kind in
                # `REFRESHABLE` has a probe.
                secret = await store.get(credential.secret_ref)
            except Exception:  # noqa: BLE001 -- the health check owns these refusals
                continue
            if credential_health(credential, now=moment) not in RUNNABLE_HEALTH:
                continue
            result = await probe_credential(
                credential.provider, credential.kind, secret, http=client
            )
            if result is None:
                continue
            probed.append(credential_id)
            if result.verdict is ProbeVerdict.REJECTED:
                # Independent write first: the in-session flush would hold the
                # row lock the independent connection has to wait on.
                independent, persisted = await _persist_revocation(
                    session, credential_id, moment
                )
                if not independent:
                    credential.revoked_at = moment
                    store_credential_display(credential, now=moment)
                    discard_secret(session, credential.secret_ref)
                elif persisted is not None:
                    for name in (
                        "revoked_at",
                        "display_health",
                        "display_unusable_reason",
                        "display_next_at",
                        "display_generation",
                    ):
                        set_committed_value(credential, name, getattr(persisted, name))
                await session.flush()
                raise CredentialUnusable(
                    f"credential {credential.label!r} was rejected by "
                    f"{credential.provider.value} ({result.detail}); re-register it"
                )
            if result.verdict is ProbeVerdict.UNAVAILABLE:
                logger.warning(
                    "live probe of %s inconclusive: %s", credential_id, result.detail
                )
    return probed


async def _mark_chats_on(connection: AsyncConnection, credential_id: UUID) -> bool:
    """Set `look_at` on the live Task QA chats spending *credential_id*, in a savepoint
    so a locked chat row cannot stop the revocation; True when a chat was marked."""
    try:
        async with connection.begin_nested():
            result = await connection.execute(
                sa.update(TaskQaSession)
                .where(*live_chats(), TaskQaSession.credential_id == credential_id)
                .values(look_at=sa.func.now())
            )
        return result.rowcount > 0
    except sa.exc.DBAPIError as exc:
        logger.warning(
            "chats on revoked credential %s not marked: %s",
            credential_id,
            type(exc).__name__,
        )
        return False


def _credential_analysis_cancellation(
    credential_id: UUID, revoked_at: datetime
) -> sa.Update:
    """Cancel every queued run spending *credential_id* in any role: a revocation
    never narrows by deployment."""
    return (
        sa.update(Analysis)
        .where(
            runs_spending((credential_id,)),
            Analysis.status == AnalysisStatus.QUEUED,
        )
        .values(status=AnalysisStatus.CANCELLED, ended_at=revoked_at)
    )


async def _cut_runs(engine: AsyncEngine, credential_id: UUID, moment: datetime) -> None:
    """After a committed revocation, mark and cancel its queued runs that no other
    transaction holds."""
    try:
        async with AsyncSession(engine) as session, session.begin():
            await session.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            # The cancel sets no key column, so this is its own lock: it skips only a
            # row the UPDATE would wait on, which the launch or the reconcile stops.
            # Review finding shown invalid: `key_share` without `read` compiles to
            # FOR NO KEY UPDATE, so SKIP LOCKED skips a row an ordinary UPDATE holds.
            free = await session.scalars(
                sa.select(Analysis.analysis_id)
                .where(
                    runs_spending((credential_id,)),
                    Analysis.status == AnalysisStatus.QUEUED,
                )
                .with_for_update(skip_locked=True, key_share=True)
            )
            match = Analysis.analysis_id.in_(free.all())
            await mark_access_looks(session, runs=match)
            await session.execute(
                _credential_analysis_cancellation(credential_id, moment).where(match)
            )
    except Exception as exc:  # noqa: BLE001 -- the revocation is committed: never raise
        # Review finding shown invalid: a wake here finds no work. A pass takes
        # unstarted runs, whose insert woke it, and rows with a `look_at`, which this
        # rolled back; the reconcile's `mark_revoked_runs` stops the rest.
        logger.warning(
            "runs on revoked credential %s not cancelled: %s",
            credential_id,
            type(exc).__name__,
        )


async def _persist_revocation(
    session: AsyncSession, credential_id: UUID, moment: datetime
) -> tuple[bool, UserCredential | None]:
    """Return independent commit status and its newly revoked projection; refusal's
    rollback keeps that commit, while tests leave writes in their own transaction."""
    bind = session.bind
    if not isinstance(bind, AsyncEngine):
        await mark_access_looks(
            session,
            runs=runs_spending((credential_id,)),
            chats=TaskQaSession.credential_id == credential_id,
        )
        await session.execute(_credential_analysis_cancellation(credential_id, moment))
        wake_dispatcher_on_commit(session.sync_session)
        return False, None
    async with bind.connect() as connection:
        try:
            await connection.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            result = await connection.execute(
                sa.update(UserCredential)
                .where(
                    UserCredential.credential_id == credential_id,
                    UserCredential.revoked_at.is_(None),
                )
                .values(revoked_at=moment)
                .returning(
                    UserCredential.provider,
                    UserCredential.kind,
                    UserCredential.label,
                    UserCredential.expires_at,
                    UserCredential.revoked_at,
                    UserCredential.secret_ref,
                )
            )
            metadata = result.mappings().one_or_none()
            persisted = None
            if metadata is not None:
                persisted = UserCredential(**metadata)
                store_credential_display(persisted, now=moment)
                await connection.execute(
                    sa.update(UserCredential)
                    .where(UserCredential.credential_id == credential_id)
                    .values(
                        display_health=persisted.display_health,
                        display_unusable_reason=persisted.display_unusable_reason,
                        display_next_at=persisted.display_next_at,
                        display_generation=persisted.display_generation,
                    )
                )
            await _mark_chats_on(connection, credential_id)
            await connection.commit()
        except sa.exc.DBAPIError as exc:
            await connection.rollback()
            logger.warning(
                "revocation of %s not persisted independently: %s",
                credential_id,
                type(exc).__name__,
            )
            return False, None
    # Review finding shown invalid: no admission lock, so a revoke commits without
    # waiting for a submission. A run queued after `_cut_runs` reads starts nothing:
    # its launch reads this committed revocation and refuses, as
    # `test_a_queued_run_a_revoke_skipped_is_refused_at_launch` shows.
    await _cut_runs(bind, credential_id, moment)
    start_gateway_cleanup([] if persisted is None else [persisted.secret_ref])
    return True, persisted


class CredentialPreflight:
    """Refresh, then probe once per request, each credential a run will use (166): named
    ids up front, selection's picks after; a longer declared run rechecks refresh."""

    def __init__(
        self,
        session: AsyncSession,
        store: SecretStore,
        *,
        user_id: str,
        enabled: bool = True,
        http: httpx.AsyncClient | None = None,
        now: datetime | None = None,
    ) -> None:
        self._session = session
        self._store = store
        self._user_id = user_id
        self._enabled = enabled
        self._http = http
        self._now = now
        #: Credential -> the longest run it was refreshed for; probed once each.
        self._done: dict[UUID, float] = {}
        #: The longest run any job in this request declares (`cover`).
        self._floor = 0.0

    def cover(self, run_seconds: float) -> None:
        """Refresh every credential for at least *run_seconds* on its first check, so no
        later job's longer run refreshes it after this request wrote rows naming it."""
        self._floor = max(self._floor, run_seconds)

    async def __call__(
        self, credential_ids: Sequence[UUID | None], *, run_seconds: float = 0.0
    ) -> None:
        """Refresh then probe each named credential once; a longer *run_seconds* than
        its last refresh covered refreshes it again."""
        # A refresh locks the credential row from its own connection. A job row this
        # request already wrote holds that row too, so a later refresh would deadlock.
        # Review (PR 1379), kept global: submit picks some credentials per job
        # (`select_credentials_for_job`), so a per-credential floor would miss them. A
        # comparison may refresh one arm's credential for a sibling's longer run; a
        # failed refresh refuses the whole launch, which then keeps no job.
        run_seconds = max(run_seconds, self._floor)
        # The routers check named ids with no run length before submit declares the
        # task's run, so a longer run refreshes an id again.
        pending = [
            credential_id
            for credential_id in dict.fromkeys(credential_ids)
            if credential_id is not None
            and run_seconds > self._done.get(credential_id, -1.0)
        ]
        if not pending:
            return
        unprobed = [
            credential_id
            for credential_id in pending
            if credential_id not in self._done
        ]
        self._done.update(dict.fromkeys(pending, run_seconds))
        await preflight_refresh(
            self._session,
            self._store,
            user_id=self._user_id,
            credential_ids=pending,
            now=self._now,
            http=self._http,
            run_seconds=run_seconds,
        )
        if unprobed:
            await preflight_probe(
                self._session,
                self._store,
                user_id=self._user_id,
                credential_ids=unprobed,
                now=self._now,
                http=self._http,
                enabled=self._enabled,
            )


async def reresolve_for_retry(
    session: AsyncSession,
    *,
    user_id: str,
    bindings: Sequence[tuple[CredentialRole, UUID]],
) -> list[tuple[CredentialRole, UUID]]:
    """Keep original owned credentials; defaults never authorize substitution."""
    for role, credential_id in bindings:
        credential = await read_credential(
            session, credential_id=credential_id, user_id=user_id
        )
        health = credential_health(credential)
        if health not in RUNNABLE_HEALTH:
            raise CredentialUnusable(
                f"{role.value} credential is {health.value}; "
                "retry requires the original credential. Reconnect it in Settings "
                "if supported, or explicitly select a credential for a new run. "
                "Saved credentials and defaults do not authorize replacement."
            )
    return list(bindings)


async def rerun_credential(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    role: CredentialRole,
    judge_id: UUID | None = None,
    judge_replaced: bool = False,
    spendless: bool = False,
) -> UUID | None:
    """A new run's key for *role*: its stored one while that runs, else the owner's
    default or only key of its provider and kind, then for *spendless* agents any."""
    # Review finding shown invalid: the run form fills the judge key with this same
    # default-or-only pick (`selectPreferredCredential`, run-setup.tsx), and this only
    # replaces a key the run named, with its owner's own key of that provider and
    # kind; a run that named no judge key still names none.
    stored = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    health = credential_health(stored)
    if health in RUNNABLE_HEALTH:
        return credential_id

    def fits(credential: UserCredential) -> bool:
        """Whether *credential* has the stored key's provider and kind."""
        return credential.provider is stored.provider and credential.kind is stored.kind

    runnable = [
        credential
        for credential in await list_credentials(session, user_id=user_id)
        if credential_health(credential) in RUNNABLE_HEALTH
        and not _is_non_model_credential(credential)
    ]
    # The run's judge key is never an agent candidate, as in auto-selection.
    usable = [c for c in runnable if c.credential_id != judge_id]
    # A replaced judge's key breaks an agent tie it can run, since marking another key
    # of its kind only moves the judge; the launch accepts one key for both (PR 2846).
    shared = [
        c
        for c in runnable
        if judge_replaced and c.credential_id == judge_id and (spendless or fits(c))
    ]
    # The launch checked this run's route and judge against the key's provider and
    # kind alone, so a key of both runs it the same way, gateway or not (PR 2846).
    candidates = [credential for credential in usable if fits(credential)]
    picked = preferred_credential(candidates)
    if picked is None and candidates:
        picked = preferred_credential([*candidates, *shared])
    if picked is not None:
        return picked.credential_id
    keys = (
        f"{stored.provider.value} "
        f"{CREDENTIAL_KIND_LABELS.get(stored.kind, stored.kind.value)}s"
    )
    markable = bool(candidates)
    if spendless and not candidates:
        # Spendless agents then take any key or none, as `select_credentials_for_job`
        # picks; tied defaults leave the refusal below, cleared by a key of this kind.
        fallback = preferred_credential(usable)
        if fallback is None and usable:
            fallback = preferred_credential([*usable, *shared])
        if fallback is not None or not usable:
            return None if fallback is None else fallback.credential_id
        if not any(credential.is_default for credential in usable):
            # With no default among them, marking any one clears it (review, PR 2846).
            keys, markable = "keys", True
    fix = (
        f"several of your other {keys} could replace it: mark one as the default in "
        "Settings"
        if markable
        else f"none of your other {keys} can replace it: add one in Settings"
    )
    raise CredentialUnusable(
        f"{unusable_reason(stored, health)}; it was this run's {role.value} key, and "
        f"{fix}, then try again"
    )


async def select_credentials_for_job(
    session: AsyncSession,
    *,
    user_id: str,
    agents: Sequence[str],
    agent_credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
    task_default_judge: bool = False,
) -> dict[CredentialRole, UserCredential]:
    """Which stored credentials this run should use, by role.

    **Auto-selection exists because the alternative is a vault nobody uses.** A
    contributor who has stored one subscription and submits a `claude-code` run
    should not have to paste a UUID to get the thing they registered.

    The two roles are selected on completely different evidence, and conflating
    them is what made the first version of this unable to run the corpus:

    * **agent** -- determined from the pinned Harbor factory/class declarations.
      If the named agents resolve to exactly one provider and a common
      credential kind, take that live runnable credential. If every agent is in
      `SPENDLESS_AGENTS`, fall back to the user's single live credential -- that
      is the gate's ladder, where the spend is the judge's. An agent Harbor
      cannot place selects nothing: "they only have one credential, so use it"
      is a guess about which provider an unknown agent authenticates against.
      No agents at all (a regrade's judge-only call) selects no agent either.

    * **judge** -- **never inferred, only named.** It is the *rubric* that
      picks the judge model, and we do not parse rubrics. Guessing "their other
      credential" would bill a subscription the submitter never pointed at this
      run. A run that needs a judge credential and has none fails inside
      rewardkit with `Missing credentials`, which is a bad failure -- but a
      wrong-credential charge is a worse one, and 102 is where the rubric
      becomes readable.

    **A named credential short-circuits selection for its role**, which is not
    a convenience -- it is the difference between the escape hatch working and
    not existing. Running selection first meant a user with two credentials of
    one provider hit `CredentialSelectionAmbiguous` *before* their explicit id
    was read, so the 409 told them to name one explicitly, which is exactly
    what they had done. Worse, the same raise escaped the gate's oracle
    chaining out through `JobService.poll`, rolling back a completed ingest and
    re-polling into the identical crash forever.

    Both rules refuse ambiguity rather than picking. An empty dict is a real
    answer and the backwards-compatible one: no credentials means the run
    remains unattributed unless a real platform provider supplies credentials.
    """
    selected: dict[CredentialRole, UserCredential] = {}

    if judge_credential_id is not None:
        selected[CredentialRole.JUDGE] = await assert_usable_for_run(
            session,
            credential_id=judge_credential_id,
            user_id=user_id,
            role=CredentialRole.JUDGE,
            task_default_judge=task_default_judge,
        )
    if agent_credential_id is not None:
        explicit = await assert_usable_for_run(
            session, credential_id=agent_credential_id, user_id=user_id
        )
        if not set(agents) <= SPENDLESS_AGENTS:
            credential_requiring_agents = [
                agent for agent in agents if agent not in SPENDLESS_AGENTS
            ]
            requirements = credential_requirements_for_agents(
                credential_requiring_agents
            )
            for agent, requirement in zip(
                credential_requiring_agents, requirements, strict=True
            ):
                if explicit.kind is CredentialKind.API_PROXY and launch_proxy_supported(
                    agent, explicit.provider
                ):
                    continue
                if requirement is None:
                    raise CredentialUnusable(
                        f"credential mapping unavailable for agent {agent}"
                    )
                provider, kinds = requirement
                if explicit.provider is not provider or explicit.kind not in kinds:
                    raise CredentialUnusable(
                        f"credential {agent_credential_id} cannot run {agent}: "
                        f"the pinned Harbor agent requires {provider.value} "
                        + " or ".join(sorted(kind.value for kind in kinds))
                    )
        selected[CredentialRole.AGENT] = explicit
        # Named, so there is nothing to select and nothing that can be
        # ambiguous. Returning here is what keeps the escape hatch reachable.
        return selected
    if not agents:
        # Judge-only (a regrade or a judge re-selection): no agent needs funding.
        return selected

    live = [
        credential
        for credential in await list_credentials(session, user_id=user_id)
        if credential_health(credential) in RUNNABLE_HEALTH
        and not _is_non_model_credential(credential)
    ]
    if not live:
        return selected

    credential_requiring_agents = [
        agent for agent in agents if agent not in SPENDLESS_AGENTS
    ]
    requirements = credential_requirements_for_agents(credential_requiring_agents)
    mapped = [requirement for requirement in requirements if requirement is not None]
    unmapped = [
        agent
        for agent, requirement in zip(
            credential_requiring_agents, requirements, strict=True
        )
        if requirement is None
    ]
    if mapped and unmapped:
        raise CredentialUnusable(
            "credential mapping unavailable for agents: "
            + ", ".join(sorted(set(unmapped)))
        )
    providers = {provider for provider, _ in mapped}
    if len(providers) > 1:
        raise CredentialSelectionAmbiguous(
            "this job names agents needing more than one provider ("
            + ", ".join(sorted(p.value for p in providers))
            + "); submit one job per provider, or name a credential explicitly"
        )

    # Whatever is already bound to the judge is not an agent candidate, in
    # *either* branch. Applying this only to the spendless fallback meant a
    # same-provider judge counted as an agent candidate and produced a false
    # ambiguity -- refusing a job whose credentials were in fact unambiguous.
    #
    # Compared by `credential_id` rather than by `is`: object identity happens
    # to hold inside one session's identity map and stops holding the moment
    # either row is loaded through a different session, which is a bug that
    # would surface only under concurrency.
    judge = selected.get(CredentialRole.JUDGE)
    judge_id = judge.credential_id if judge is not None else None
    available = [c for c in live if c.credential_id != judge_id]

    if providers and len(mapped) == len(credential_requiring_agents):
        accepted_kinds = set.intersection(*(set(kinds) for _, kinds in mapped))
        candidates = [
            c for c in available if c.provider in providers and c.kind in accepted_kinds
        ]
    elif set(agents) <= SPENDLESS_AGENTS:
        candidates = available
    else:
        return selected

    if not candidates:
        return selected
    preferred = preferred_credential(candidates)
    if preferred is None:
        raise CredentialSelectionAmbiguous(
            "more than one stored credential could run this job ("
            + ", ".join(sorted(repr(c.label) for c in candidates))
            + "); name one explicitly with credential_id"
        )
    selected[CredentialRole.AGENT] = preferred
    return selected


async def candidate_credentials_for_agent(
    session: AsyncSession,
    *,
    user_id: str,
    agent: str,
    include_revoked: bool = False,
    credentials: Sequence[UserCredential] | None = None,
) -> tuple[
    tuple[CredentialProvider, frozenset[CredentialKind]] | None, list[UserCredential]
]:
    """Match the user's vault or its snapshot to the job's agent requirement."""
    spendless = agent in SPENDLESS_AGENTS
    requirement = None if spendless else credential_requirements_for_agents([agent])[0]
    if not spendless and requirement is None:
        return None, []
    all_candidates = (
        credentials
        if credentials is not None
        else await list_credentials(
            session, user_id=user_id, include_revoked=include_revoked
        )
    )
    if requirement is None:
        return None, [c for c in all_candidates if not _is_non_model_credential(c)]
    provider, kinds = requirement
    return requirement, [
        c
        for c in all_candidates
        if (c.provider is provider and c.kind in kinds)
        or (
            c.kind is CredentialKind.API_PROXY
            and supports_proxy(agent)
            and offers_proxy(agent, c.provider)
        )
    ]


async def runnable_credentials_for_agent(
    session: AsyncSession,
    *,
    user_id: str,
    agent: str,
    credentials: Sequence[UserCredential] | None = None,
) -> list[UserCredential]:
    """Every live credential of this user that could run one agent right now."""
    _, candidates = await candidate_credentials_for_agent(
        session, user_id=user_id, agent=agent, credentials=credentials
    )
    return [c for c in candidates if credential_health(c) in RUNNABLE_HEALTH]


async def resolve_job_credentials(
    session: AsyncSession,
    store: SecretStore,
    *,
    bindings: Mapping[CredentialRole, UUID],
    user_id: str,
    harness: str | None = None,
    job: JobSubmission | None = None,
    judge_defaults: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> dict[CredentialRole, CredentialMaterial]:
    """Resolve each credential without collapsing its security role.

    The old return value merged both roles into Harbor's ambient environment.
    A contributed task could then declare an agent variable in
    ``[verifier.env]`` and receive the agent's subscription token. Returning a
    role-keyed mapping lets the runner use Harbor's distinct agent and verifier
    channels. Opposite requirements for the same variable are valid now: each
    role gets its own environment, so neither can erase or override the other.
    """
    resolved_by_role: dict[CredentialRole, CredentialMaterial] = {}
    judge_env = {row.name: row.value for row in job.env} if job is not None else {}
    judge_env.update(judge_defaults or {})
    judge = judge_provider_for_selector(judge_env.get("REWARDKIT_JUDGE"))
    judge_harness = judge.harness if judge else None

    def _job_proxy_use(current_role: CredentialRole) -> Callable[[], ProxyUse]:
        """Defer ProxyUse.job construction until an API_PROXY credential needs it."""

        def build() -> ProxyUse:
            """Build the single-agent proxy grant for this job role."""
            assert job is not None
            return ProxyUse.job(job, current_role, judge_defaults)

        return build

    for role, credential_id in bindings.items():
        resolved_by_role[role] = await resolve_for_run(
            session,
            store,
            credential_id=credential_id,
            user_id=user_id,
            now=now,
            harness=harness if role is CredentialRole.AGENT else judge_harness,
            proxy_use=_job_proxy_use(role) if job is not None else None,
        )
    return resolved_by_role


def _reject_inadmissible_secret(
    provider: CredentialProvider, kind: CredentialKind, secret: str
) -> None:
    """The material checks registration and replacement share, before any lock."""
    # First, because this refusal protects the artifacts of every future run
    # rather than this user's account. Raises `CredentialTooShort`.
    require_credential_shape(secret)

    # Then the one provider whose wrong credential fails *silently*. Every
    # other mismatch surfaces as an auth error from the provider; `agy` falls
    # through to interactive browser sign-in and waits out the trial timeout
    # with nothing in the failure pointing at the credential. Registration is
    # where a person is present to read the reason.
    # A pair whose path was measured absent can only ever fail, so it is
    # refused here rather than stored to report `unsupported` forever. Merely
    # unresearched pairs are untouched -- SPEC 5.3c stores those deliberately.
    reject_kind_without_a_path(provider, kind)
    if kind is CredentialKind.ADMIN_KEY and provider not in ADMIN_KEY_PROVIDERS:
        raise CredentialShapeRejected(
            f"{provider_display_name(provider)} admin keys have no usage reader yet"
        )

    if kind is CredentialKind.API_PROXY:
        return
    if service_credential_kinds(provider):
        require_header_safe_secret(secret)
    if provider is CredentialProvider.ANTIGRAVITY:
        reject_wrong_antigravity_token(secret)
    if provider is CredentialProvider.XAI:
        reject_wrong_grok_session(secret)
    if (
        provider is CredentialProvider.CURSOR
        and kind is CredentialKind.OAUTH_SUBSCRIPTION
    ):
        reject_wrong_cursor_login(secret)
    if (
        provider is CredentialProvider.META
        and kind is CredentialKind.OAUTH_SUBSCRIPTION
    ):
        reject_wrong_muse_login(secret)


async def _live_names(
    session: AsyncSession, user_id: str, excluding: UUID | None
) -> set[str]:
    """The names *user_id*'s live saved keys hold, leaving out one row when given."""
    query = sa.select(UserCredential.label).where(
        UserCredential.user_id == user_id, UserCredential.revoked_at.is_(None)
    )
    if excluding is not None:
        query = query.where(UserCredential.credential_id != excluding)
    return set(await session.scalars(query))


async def free_saved_key_name(session: AsyncSession, *, user_id: str, text: str) -> str:
    """*text* as a name this user has free, numbered when it is taken."""
    base = saved_key_name(text)
    taken = await _live_names(session, user_id, None)
    if base not in taken:
        return base
    return next(
        name for number in count(2) if (name := f"{base}_{number}") not in taken
    )


async def _reject_taken_name(
    session: AsyncSession,
    *,
    user_id: str,
    label: str,
    excluding: UUID | None = None,
) -> None:
    """Refuse a name another of this user's live keys holds; the index arbitrates."""
    if label in await _live_names(session, user_id, excluding):
        raise CredentialConflict(
            f"you already have a saved key named {label!r}; pick another name"
        )


async def _store_or_request_listings(
    session: AsyncSession,
    *,
    credential: UserCredential,
    listed: ModelCatalog | None,
) -> None:
    """Store a gateway key's validated catalog as its group's list (its own, on a
    per-key row), or queue its groups for the main VM's sweep."""
    if credential.kind is CredentialKind.API_PROXY:
        if listed is None:
            raise CredentialShapeRejected("Missing API proxy model listing")
        credential.proxy_url = listed.endpoint.removesuffix("/v1/models")
        store_proxy_catalog(credential, listed)
        return
    if listed is None:
        await request_sign_in_listings(
            session,
            user_id=credential.user_id,
            credential_id=credential.credential_id,
            provider=credential.provider,
            kind=credential.kind,
        )
        return
    models = [model_to_json(model) for model in listed.models]
    for row in listing_groups(credential.provider, credential.kind):
        harness = listing_provider_id(row)
        await record_listing(
            session,
            group=ListingGroup(
                user_id=credential.user_id,
                harness=harness,
                kind=credential.kind,
                sign_in=listing_sign_in(harness, credential.credential_id),
            ),
            version=UNVERSIONED,
            models=models,
            reason=None,
            reported_version=None,
            listed_with=credential.credential_id,
        )


async def register_credential(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    salt: str,
    label: str | None = None,
    default_name: str | None = None,
    expires_at: datetime | None = None,
    admin_credential_id: UUID | None = None,
    stated: StatedBalance | None = None,
    listed: ModelCatalog | None = None,
    tailnet_id: UUID | None = None,
    tailnet_ref: str | None = None,
) -> UserCredential:
    """Store a credential and return its metadata row.

    The secret goes to the `SecretStore` and its reference to Postgres. The
    return value is an ORM row that has never held the plaintext, so a caller
    that serialises it wholesale still cannot leak one -- which is a better
    guarantee than a response model that remembers to exclude a field.

    **`label` is optional and defaults to the provider's display name in the
    saved-key name format, numbered when taken.** `default_name` replaces that
    display name for a caller with its own, such as an import.
    Nobody is required to invent a name to get a working credential, and a
    contributor who declines to name one gets `openrouter` rather than "" or
    a 422 -- production found a row named after the debug run that created it
    (`run-104-apex`), which is the failure mode this default exists to make
    impossible: an empty or missing label was never refused, so nothing stops
    a client from sending its own ad-hoc string, but at least an *absent* one
    now reads as something a person recognises.
    """
    _reject_inadmissible_secret(provider, kind, secret)
    if stated is not None:
        _reject_balance_without_spend_read(provider, kind)
    if admin_credential_id is not None:
        await _assignable_admin_key(
            session,
            user_id=user_id,
            provider=provider,
            kind=kind,
            admin_credential_id=admin_credential_id,
        )

    await lock_secret_registry(session)
    printed = await reject_duplicate_credential(
        session,
        user_id=user_id,
        provider=provider,
        secret=secret,
        salt=salt,
    )
    if label is None:
        label = await free_saved_key_name(
            session,
            user_id=user_id,
            text=default_name or provider_display_name(provider),
        )
    else:
        await _reject_taken_name(session, user_id=user_id, label=label)

    # No per-user limit, by the owner's decision (PR 1679): a user holds as many
    # credentials as the work needs, and no incident or measurement called for a cap.
    if tailnet_id:
        await check_tailnet(session, user_id, tailnet_id, tailnet_ref)
    ref = await store.put(secret)
    # Review finding shown invalid: a file's own expiry wins over a stated one, as on
    # replacement and refresh (`_row_expiry`), so the row reads the date its token
    # carries; a stated date stays where no reader exists. Unknown expiry reads as due,
    # which would spend a fresh sign-in's refresh token.
    expires_at = _row_expiry(provider, kind, secret) or expires_at
    credential = UserCredential(
        user_id=user_id,
        provider=provider,
        kind=kind,
        label=label,
        secret_ref=ref,
        fingerprint=printed,
        tailnet_id=tailnet_id,
        hint=hint(secret),
        expires_at=expires_at,
        admin_credential_id=admin_credential_id,
        stated_balance=None if stated is None else stated.amount,
        stated_balance_on=None if stated is None else stated.on,
    )
    try:
        store_credential_display(credential)
        session.add(credential)
        await session.flush()
    except BaseException:
        # The loser of a concurrent registration leaves a file no row names, and nothing
        # reaches it: `delete` runs only after a revoke commits, which needs a row.
        #
        # This closes the flush window, which is the one the race actually
        # uses. It does not close a failure *after* the flush and before the
        # request-scoped commit; the next worker start deletes that residue.
        with contextlib.suppress(sa.exc.InvalidRequestError):
            session.expunge(credential)
        await store.delete(ref)
        raise
    # Store a gateway key's validated list at once, or queue each group it joins.
    await _store_or_request_listings(
        session,
        credential=credential,
        listed=listed,
    )
    return credential


async def list_credentials(
    session: AsyncSession, *, user_id: str, include_revoked: bool = False
) -> list[UserCredential]:
    """The caller's own credentials, newest first.

    Revoked rows are excluded by default and available on request: they are
    kept so a past trial's provenance survives, not so the settings page is a
    graveyard. A user who wants to know what they used to hold can ask.
    """
    query = sa.select(UserCredential).where(UserCredential.user_id == user_id)
    if not include_revoked:
        query = query.where(UserCredential.revoked_at.is_(None))
    result = await session.scalars(query.order_by(UserCredential.created_at.desc()))
    return list(result)


async def read_credential(
    session: AsyncSession, *, credential_id: UUID, user_id: str
) -> UserCredential:
    """One credential, scoped to its owner.

    Ownership is checked *after* the lookup and raises `CredentialForbidden`
    rather than `CredentialNotFound`, deliberately: collapsing the two would
    make the API's 404 a membership oracle, but the honest answer here matters
    more -- an admin who asks for another user's credential should be told no,
    not told it does not exist, because the second is a lie that hides a
    boundary somebody might otherwise notice they crossed.
    """
    credential = await session.get(UserCredential, credential_id)
    if credential is None:
        raise CredentialNotFound(str(credential_id))
    if credential.user_id != user_id:
        raise CredentialForbidden(str(credential_id))
    return credential


async def _read_credential_for_update(
    session: AsyncSession, *, credential_id: UUID, user_id: str
) -> UserCredential:
    credential = await session.scalar(
        sa.select(UserCredential)
        .where(UserCredential.credential_id == credential_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if credential is None:
        raise CredentialNotFound(str(credential_id))
    if credential.user_id != user_id:
        raise CredentialForbidden(str(credential_id))
    return credential


async def rename_credential(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    label: str,
) -> UserCredential:
    """Change this credential's display name; material changes go through
    `replace_credential_secret`. Owner only, admin not implied."""
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    # Take registration's lock, so a name another save or rename takes has committed
    # before this check reads the live names.
    await lock_secret_registry(session)
    await session.refresh(credential, with_for_update=True)
    if credential.revoked_at is None:
        await _reject_taken_name(
            session, user_id=user_id, label=label, excluding=credential_id
        )
    credential.label = label
    store_credential_display(credential)
    await session.flush()
    return credential


async def replace_credential_secret(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    secret: str,
    salt: str,
    listed: ModelCatalog | None = None,
    tailnet_id: UUID | None = None,
    tailnet_ref: str | None = None,
) -> tuple[UserCredential, str | None]:
    """Swap this credential's material in place behind registration's checks.

    Returns the replaced ref, for the caller to delete once this commits."""
    # Ownership before locks, then the refresh publish's own lock order.
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    # As revoke does: a submission under this lock admits the old key or the new.
    await lock_credential_admission_scope(session, credential_id=credential_id)
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": refresh_lock_key(credential_id)},
    )
    # Registry before row cannot deadlock a launch: the worker commits its
    # last_used_at row lock after building the spec, before its redaction capture
    # takes this registry lock, so no launch waits here while holding the row.
    await lock_secret_registry(session)
    credential = await _read_credential_for_update(
        session, credential_id=credential_id, user_id=user_id
    )
    await session.refresh(credential)
    if credential.revoked_at is not None:
        # A conflict, so a revoke racing the edit answers the router's own 409.
        raise CredentialConflict(unusable_reason(credential, CredentialHealth.REVOKED))
    _reject_inadmissible_secret(credential.provider, credential.kind, secret)
    printed = await reject_duplicate_credential(
        session,
        user_id=user_id,
        provider=credential.provider,
        secret=secret,
        salt=salt,
        excluding=credential_id,
    )
    # Still a no-op after a platform refresh moved the blob: the original upload's
    # refresh token was rotated away (oauth_refresh.py), so writing it back would
    # swap a live login for a spent one.
    if printed == credential.fingerprint and not (
        credential.kind is CredentialKind.API_PROXY
        and listed
        and (
            listed.endpoint != f"{credential.proxy_url}/v1/models"
            or credential.tailnet_id != tailnet_id
        )
    ):
        return credential, None

    # A different login may be refused or see other models, so its groups are listed
    # again, trying it first. Before `store.put`, so a failed flush leaves no new blob.
    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=credential_id,
        provider=credential.provider,
        kind=credential.kind,
    )
    await _store_or_request_listings(
        session,
        credential=credential,
        listed=listed,
    )
    if tailnet_id:
        await check_tailnet(session, user_id, tailnet_id, tailnet_ref)
    credential.tailnet_id = tailnet_id
    replaced = credential.secret_ref
    ref = await store.put(secret)
    credential.secret_ref = ref
    credential.fingerprint = printed
    credential.hint = hint(secret)
    # Review: clearing an expiry here needs no wake. A live conversation's earlier
    # deadline polls this row, `session_revoked` finds no expiry, and it waits again.
    credential.expires_at = _row_expiry(credential.provider, credential.kind, secret)
    # The login's gateway entries now name a replaced key; the cleanup pass drops them.
    request_gateway_cleanup(session)
    try:
        store_credential_display(credential)
        await session.flush()
    except BaseException:
        # Same guard as `register_credential`: no material without its row.
        await store.delete(ref)
        raise
    return credential, replaced


async def _assignable_admin_key(
    session: AsyncSession,
    *,
    user_id: str,
    provider: CredentialProvider,
    kind: CredentialKind,
    admin_credential_id: UUID,
) -> UserCredential:
    """The owner's live admin key for this provider, or the reason it cannot be."""
    if kind is not CredentialKind.API_KEY:
        raise CredentialShapeRejected("only an API key can be assigned an admin key")
    admin = await session.get(UserCredential, admin_credential_id)
    # Another person's key is "not found" here, so the refusal says nothing about it.
    if admin is None or admin.user_id != user_id:
        raise CredentialShapeRejected("that admin key was not found")
    if admin.kind is not CredentialKind.ADMIN_KEY:
        raise CredentialShapeRejected(f"{admin.label!r} is not an admin key")
    if admin.provider is not provider:
        raise CredentialShapeRejected(
            f"{admin.label!r} is a {provider_display_name(admin.provider)} admin key"
        )
    if admin.revoked_at is not None:
        raise CredentialShapeRejected(f"admin key {admin.label!r} was revoked")
    return admin


async def assign_admin_key(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    admin_credential_id: UUID | None,
) -> UserCredential:
    """Point an API key at the admin key it reads spend through, or at none."""
    # Lock the registry, then the row, as rename does, so no renaming edit deadlocks.
    await lock_secret_registry(session)
    credential = await _read_credential_for_update(
        session, credential_id=credential_id, user_id=user_id
    )
    if admin_credential_id is not None:
        await _assignable_admin_key(
            session,
            user_id=user_id,
            provider=credential.provider,
            kind=credential.kind,
            admin_credential_id=admin_credential_id,
        )
    credential.admin_credential_id = admin_credential_id
    await session.flush()
    return credential


def _reject_balance_without_spend_read(
    provider: CredentialProvider, kind: CredentialKind
) -> None:
    """Only a key that reads spend since a day can estimate from an entered balance."""
    if (provider, kind) not in SPEND_SINCE_READERS:
        raise CredentialShapeRejected("only an admin key can carry an entered balance")


async def set_stated_balance(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
    stated: StatedBalance | None,
) -> UserCredential:
    """Set or clear an admin key's entered balance; a saved answer from another balance
    is hidden by `stored_usage_reports`, even one a check in flight writes later."""
    # Registry, then row, as assignment and rename take them, so no edit deadlocks.
    # Review: a revoked row is not refused, as rename and assignment do not refuse one;
    # Settings offers no Edit on it, and Check usage never reads it.
    await lock_secret_registry(session)
    credential = await _read_credential_for_update(
        session, credential_id=credential_id, user_id=user_id
    )
    if stated is not None:
        _reject_balance_without_spend_read(credential.provider, credential.kind)
    amount = None if stated is None else stated.amount
    day = None if stated is None else stated.on
    credential.stated_balance = amount
    credential.stated_balance_on = day
    await session.flush()
    return credential


async def set_default_credential(
    session: AsyncSession, *, credential_id: UUID, user_id: str
) -> UserCredential:
    """Make this runnable credential its provider's one default, taking the mark from
    the owner's other sign-ins, keys and proxies there."""
    credential = await _assert_live(
        session, credential_id=credential_id, user_id=user_id
    )
    if _is_service_credential(credential):
        raise CredentialUnusable(
            f"credential {credential.label!r} is a service credential and cannot "
            "be set as a default"
        )
    provider_rows = list(
        await session.scalars(
            sa.select(UserCredential)
            .where(
                UserCredential.user_id == user_id,
                UserCredential.provider == credential.provider,
                UserCredential.revoked_at.is_(None),
            )
            .order_by(UserCredential.credential_id)
            .with_for_update()
        )
    )
    for row in provider_rows:
        row.is_default = False
    await session.flush()
    credential.is_default = True
    await session.flush()
    return credential


async def revoke_credential(
    session: AsyncSession,
    *,
    credential_id: UUID,
    user_id: str,
) -> UserCredential:
    """Revoke now; the caller deletes the secret once this commits, as an edit does.

    Idempotent: a retry after a timeout gets the same row back, not an error.
    """
    # Establish ownership before taking locks on jobs that name this credential.
    # Activation already owns its JobSubmission row before it locks the
    # credential. Revoke must use the same job -> credential order or the two
    # transactions can deadlock while a queued job is starting.
    await read_credential(session, credential_id=credential_id, user_id=user_id)
    # A concurrent submission holds this lock until its route is committed, so
    # the active-job query below cannot miss a route that later becomes visible.
    # Conversely, a submission that waits here will observe this revocation.
    await lock_credential_admission_scope(session, credential_id=credential_id)
    active_route_jobs = sa.select(JobGatewayRoute.job_id).where(
        JobGatewayRoute.credential_id == credential_id,
        JobGatewayRoute.released_at.is_(None),
    )
    # A live judge or seat route spends the login too, so its job is asked to cancel.
    role_route_jobs = sa.select(PluginRunGatewayRoute.run_id).where(
        PluginRunGatewayRoute.credential_id == credential_id,
        job_owned_role(),
        PluginRunGatewayRoute.released_at.is_(None),
    )
    active_jobs = list(
        await session.scalars(
            sa.select(JobSubmission)
            .where(
                sa.or_(
                    JobSubmission.job_id.in_(active_route_jobs),
                    JobSubmission.job_id.in_(role_route_jobs),
                ),
                JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            )
            .order_by(JobSubmission.job_id)
            .with_for_update(key_share=True)
        )
    )
    # A refinement job has no submission to cancel, so its keys end here.
    await end_refinement_routes(
        session, PluginRunGatewayRoute.credential_id == credential_id
    )
    await lock_secret_registry(session)
    credential = await _read_credential_for_update(
        session, credential_id=credential_id, user_id=user_id
    )
    # ``read_credential`` populated the identity map before the lock. Refresh
    # while holding it so a concurrent committed revoke stays idempotent.
    await session.refresh(credential)
    if credential.revoked_at is not None:
        return credential
    moment = datetime.now(UTC)
    credential.is_default = False
    revoked_at = moment
    credential.revoked_at = revoked_at
    store_credential_display(credential, now=moment)
    for job in active_jobs:
        job.cancel_requested_at = job.cancel_requested_at or revoked_at
    # A Task QA chat spending it stops at its next look, which no status change sets.
    # Review finding shown invalid: this UPDATE skips a chat that is not live, so it
    # never waits on a launch, which holds its chat row while `execution` is NULL. A
    # new holder of a live chat row must lock the registry before it, as revoke does.
    await mark_access_looks(
        session,
        runs=runs_spending((credential_id,)),
        chats=TaskQaSession.credential_id == credential_id,
    )
    await session.execute(_credential_analysis_cancellation(credential_id, revoked_at))
    wake_dispatcher_on_commit(session.sync_session)
    # The pass drops the login's entries no run holds, and its log contexts.
    request_gateway_cleanup(session)
    # Flushed first, so `forget_sign_in`'s count of live sign-ins leaves it out.
    await session.flush()
    await forget_sign_in(
        session,
        user_id=user_id,
        credential_id=credential_id,
        provider=credential.provider,
        kind=credential.kind,
    )
    return credential


async def _referenced_secret_refs(
    session: AsyncSession, *, retired: bool = True
) -> set[str]:
    """Every ref a row names; `retired=False` drops rows whose material is gone, except
    those a resumed conversation can revive."""
    referenced: set[str] = set()
    for column in _SECRET_REFERENCE_COLUMNS:
        stmt = sa.select(column)
        # Review finding shown invalid: main's sweep kept plugin refs too, so
        # no leak is new; a key a failed commit leaves at a released ref is
        # replaced at that route's next mint.
        if not retired and column.class_.__tablename__ not in _SECRET_OWNER_REVIVABLE:
            stmt = stmt.where(
                _SECRET_OWNER_RETIRED[column.class_.__tablename__].is_(None)
            )
        referenced.update(ref for ref in await session.scalars(stmt) if ref)
    return referenced


async def _live_secret_refs(session: AsyncSession) -> set[str]:
    live: set[str] = set()
    for column in _SECRET_REFERENCE_COLUMNS:
        retired = _SECRET_OWNER_RETIRED[column.class_.__tablename__]
        stmt = sa.select(column).where(column.is_not(None), retired.is_(None))
        written = _SECRET_OWNER_WRITTEN.get(column.class_.__tablename__)
        if written is not None:
            stmt = stmt.where(written.is_not(None))
        live.update(await session.scalars(stmt))
    return live


async def _launching_key_refs(
    session: AsyncSession, lifecycle: GatewayRouteLifecycle
) -> set[str]:
    """The refs a launch writes before it commits the row naming them: a plugin route's
    key on this gateway, and an unfinished job's own-key judge."""
    # Review (a key on another gateway is missed) does not hold: a process mints on its
    # own gateway alone, a release stops it before the next one starts, and the API
    # commits a refinement job's route before it mints.
    routes = await session.scalars(sa.select(PluginRunGatewayRoute.route_id))
    jobs = await session.scalars(
        sa.select(JobSubmission.job_id).where(
            JobSubmission.status.not_in(
                (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED)
            )
        )
    )
    judges = (role_route_id(job_id, JUDGE_ROLE) for job_id in jobs)
    return {lifecycle.secret_ref(route_id) for route_id in (*routes, *judges)}


async def orphaned_secrets(
    session: AsyncSession,
    refs: Iterable[str],
    lifecycle: GatewayRouteLifecycle | None,
    *,
    keep: Iterable[str] = (),
) -> list[str]:
    """The *refs* listed before this call that no row, launch or *keep* names. None can
    be named later, so the caller ends this transaction, then deletes them."""
    # Before the columns: a launch that ends in between has committed its row by then.
    launching = (
        set() if lifecycle is None else await _launching_key_refs(session, lifecycle)
    )
    await lock_secret_registry(session)
    live = await _referenced_secret_refs(session, retired=False)
    # By hex across backends, so a migrated store's rollback copy stays.
    named = {_secret_hex(ref) for ref in (*live, *launching, *keep)}
    return sorted(ref for ref in refs if _secret_hex(ref) not in named)


@dataclass(frozen=True)
class SecretStoreMigration:
    material: int
    copied: int
    verified: int
    rewritten: dict[str, int]
    #: Material only revoked, released or purged rows name; left behind on purpose.
    retired: int = 0


def _ref_prefix(store: ReservedSecretStore) -> str:
    return store.reference_for("prefix").split(":", 1)[0] + ":"


async def migrate_secret_store(
    session: AsyncSession,
    source: EnumerableSecretStore,
    target: ReservedSecretStore,
    *,
    dry_run: bool = False,
) -> SecretStoreMigration:
    """Copy every secret to `target` under the same hex, read each back, then move
    every reference column in this transaction; `source` is left untouched."""
    await lock_secret_registry(session)
    old, new = _ref_prefix(source), _ref_prefix(target)
    material = sorted([ref async for ref in source.iter_refs()])
    live = await _live_secret_refs(session)
    missing = sorted(ref for ref in live - set(material) if ref.startswith(old))
    if missing:
        # References are opaque `<backend>:<hex>` handles, never material, and
        # `credentials gc` prints them the same way; the operator needs them to fix it.
        raise ValueError(f"references with no material in the source: {missing}")
    # A failed delete can leave a revoked secret's material; it must not come back, so
    # it stays in `source`, the rollback copy this migration never touches.
    retired = (await _referenced_secret_refs(session)) - live
    moving = [ref for ref in material if ref not in retired]
    if dry_run:
        return SecretStoreMigration(
            len(material), 0, 0, {}, len(material) - len(moving)
        )
    copied = verified = 0
    for ref in moving:
        secret = await source.get(ref)
        moved = new + ref.removeprefix(old)
        await target.put_at(moved, secret)
        copied += 1
        if await target.get(moved) != secret:
            raise ValueError(f"{moved} did not read back as written")
        verified += 1
    rewritten: dict[str, int] = {}
    for column in (*_SECRET_REFERENCE_COLUMNS, *_SECRET_REFERENCE_COPIES):
        result = cast(
            sa.CursorResult[Any],
            await session.execute(
                sa.update(column.class_)
                .where(column.startswith(old))
                .values({column.key: new + sa.func.substr(column, len(old) + 1)})
                .execution_options(synchronize_session=False)
            ),
        )
        rewritten[f"{column.class_.__tablename__}.{column.key}"] = result.rowcount
    return SecretStoreMigration(
        len(material), copied, verified, rewritten, len(material) - len(moving)
    )


def unusable_reason(credential: UserCredential, health: CredentialHealth) -> str:
    """Why a run cannot use this credential, in words the person can act on.

    Each branch names the remedy, because these reach a contributor who is
    about to lose a run and "credential unusable" tells them nothing. The
    expiry branch in particular says refresh is not implemented rather than
    implying we might retry -- see the ticket's Review for why that is the
    honest sentence and not a placeholder.
    """
    if health is CredentialHealth.REVOKED:
        revoked = credential.revoked_at.isoformat() if credential.revoked_at else "?"
        return f"credential {credential.label!r} was revoked at {revoked}"
    if health is CredentialHealth.EXPIRED:
        expired = credential.expires_at.isoformat() if credential.expires_at else "?"
        return (
            f"credential {credential.label!r} expired at {expired}; re-register it "
            "(automatic token refresh is not implemented -- SPEC 5.3c does not "
            "specify whether we refresh, prompt, or fail)"
        )
    if credential.kind is CredentialKind.ADMIN_KEY:
        return f"credential {credential.label!r} is an admin key: {ADMIN_KEY_REASON}"
    if health is CredentialHealth.UNSUPPORTED:
        return (
            f"{credential.provider.value}/{credential.kind.value} has no verified "
            "credential mapping; its subscription terms are unresearched "
            "(SPEC 5.3c), so a run under it would be a guess about someone "
            "else's licence"
        )
    return f"credential {credential.label!r} is not usable ({health.value})"


_REPLACEMENT_FOLLOWS = 3


def _require_runnable_secret(credential: UserCredential, moment: datetime) -> None:
    """Refuse an unusable or expired access token before reading its secret."""
    health = credential_health(credential, now=moment)
    if health not in RUNNABLE_HEALTH:
        raise CredentialUnusable(unusable_reason(credential, health))
    if (
        (credential.provider, credential.kind) in REFRESHABLE
        and credential.expires_at is not None
        and credential.expires_at <= moment
    ):
        raise CredentialUnusable(f"credential {credential.label!r} is expired")


async def _runnable_secret(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    now: datetime | None = None,
) -> tuple[UserCredential, str, datetime]:
    """A runnable credential row, its secret and read time, or `CredentialUnusable`."""
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    moment = now or datetime.now(UTC)
    _require_runnable_secret(credential, moment)

    secret: str | None = None
    # A readable blob is the key this launch read the row for; an edit committing
    # after that read is ordered after the launch, as a re-check could be too.
    with contextlib.suppress(SecretNotFound):
        secret = await store.get(credential.secret_ref)
    # An edit deletes the blob it replaced once it commits; follow the row until
    # its ref holds still, gating each replacement as a later launch would.
    for _ in range(_REPLACEMENT_FOLLOWS):
        if secret is not None:
            break
        read_ref = credential.secret_ref
        await session.refresh(credential)
        if credential.secret_ref == read_ref:
            break
        _require_runnable_secret(credential, moment)
        with contextlib.suppress(SecretNotFound):
            secret = await store.get(credential.secret_ref)
    if secret is None:
        raise CredentialUnusable(
            f"credential {credential.label!r} has no material behind its "
            "reference; re-register it"
        )

    return credential, secret, moment


async def record_credential_use(
    session: AsyncSession,
    credential_id: UUID,
    moment: datetime | None = None,
    row: UserCredential | None = None,
) -> None:
    """Stamp `last_used_at` for a launch that reads the vault itself, in a transaction
    holding nothing else: a revoke locks the credential and then its runs."""
    # Review (PR 1349): stamped before the launch, as `resolve_for_run` stamps a job's
    # key before its run starts. "Last used" means last read for a launch, so a launch
    # that fails after this still counts, on every path alike.
    now = moment or datetime.now(UTC)
    # Written only when missing or past `LAST_USED_WINDOW`; a loaded `row` follows it.
    # Review finding shown invalid: orderings by this time are one window coarse, and a
    # skipped write leaves a row one window stale, as the skip asks; the clock is this
    # process's, as before, and no caller passes a `now` ahead of it.
    written = await stamp_last_used(
        session,
        UserCredential.last_used_at,
        UserCredential.credential_id == credential_id,
        now,
    )
    if written and row is not None:
        set_committed_value(row, "last_used_at", now)


async def claim_credential_use(
    session: AsyncSession,
    credential_id: UUID,
    moment: datetime | None = None,
    prepared_ref: str | None = None,
) -> str:
    """A launch's claim before it reads the vault: waits out a revoke or edit in flight,
    refuses an unusable or due replaced sign-in, stamps its use, returns the ref."""
    # Before any row lock, as revoke orders its own; shared, so a launch never queues
    # on a gateway launch's row lock or on another launch.
    await lock_credential_admission_scope(
        session, credential_id=credential_id, shared=True
    )
    credential = await session.scalar(
        sa.select(UserCredential)
        .where(UserCredential.credential_id == credential_id)
        .execution_options(populate_existing=True)
    )
    if credential is None:
        raise CredentialUnusable("the credential is gone")
    now = moment or datetime.now(UTC)
    health = credential_health(credential, now=now)
    if health not in RUNNABLE_HEALTH:
        raise CredentialUnusable(unusable_reason(credential, health))
    # Review finding shown invalid: None is main's behaviour for a caller with no
    # earlier read, the narrowest default; both launches that prepare a ref pass it.
    if (
        prepared_ref is not None
        and credential.secret_ref != prepared_ref
        and (credential.provider, credential.kind) in REFRESHABLE
        and refresh_due(credential, within=preflight_lead(credential), now=now)
    ):
        # Refreshing takes locks and a provider call, so the launch starts again, and
        # its prepare refreshes the sign-in.
        raise CredentialUnusable(
            "the sign-in was replaced after this launch read it and needs a refresh; "
            "start it again"
        )
    await record_credential_use(session, credential_id, now, credential)
    return credential.secret_ref


async def claimed_secret(
    sessions: async_sessionmaker[AsyncSession],
    store: SecretStore,
    credential_id: UUID,
    ref: str,
) -> tuple[str, str]:
    """A launch's claimed ref and its secret, claimed again in a new transaction when a
    replacement deleted the secret first."""
    while True:
        try:
            return ref, await store.get(ref)
        except SecretNotFound:
            async with sessions() as session, session.begin():
                current = await claim_credential_use(
                    session, credential_id, prepared_ref=ref
                )
            if current == ref:
                raise
            ref = current


async def read_current_secret(
    session: AsyncSession, store: SecretStore, credential: UserCredential
) -> tuple[str, str]:
    """A loaded credential's ref and secret, following the stored row when a replacement
    deleted the secret it was loaded with."""
    try:
        return credential.secret_ref, await store.get(credential.secret_ref)
    except SecretNotFound:
        return await _replacing_secret(session, store, credential)


async def _replacing_secret(
    session: AsyncSession,
    store: SecretStore,
    credential: UserCredential,
    *,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> tuple[str, str]:
    """The ref and secret the stored row names once the loaded ref proved missing."""
    ref = credential.secret_ref
    while True:
        # Nothing replaces a revoked credential's secret.
        if credential.revoked_at is not None:
            raise SecretNotFound(ref)
        current = await session.scalar(
            sa.select(UserCredential.secret_ref).where(
                UserCredential.credential_id == credential.credential_id
            )
        )
        if before_io is not None:
            await before_io()
        if current is None or current == ref:
            raise SecretNotFound(ref)
        ref = current
        with contextlib.suppress(SecretNotFound):
            return ref, await store.get(ref)


async def current_secrets(
    session: AsyncSession,
    store: SecretStore,
    credentials: Sequence[UserCredential],
    *,
    before_io: Callable[[], Awaitable[None]] | None = None,
) -> list[str]:
    """Each credential's current secret for the log maskers, missing ones skipped: the
    loaded refs are read together, then each miss's row again, one at a time."""
    # Review note: `secret_ref` is unique, so a list repeats no ref, and the reads
    # have no cap because no incident has called for one (Code rule 12).
    reads = await asyncio.gather(
        *(store.get(credential.secret_ref) for credential in credentials),
        return_exceptions=True,
    )
    secrets: list[str] = []
    for credential, read in zip(credentials, reads, strict=True):
        if isinstance(read, SecretNotFound):
            with contextlib.suppress(SecretNotFound):
                secrets.append(
                    (
                        await _replacing_secret(
                            session, store, credential, before_io=before_io
                        )
                    )[1]
                )
        elif isinstance(read, BaseException):
            raise read
        else:
            secrets.append(read)
    return [*secrets, *(text for secret in secrets for text in login_texts(secret))]


async def resolve_for_run(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    now: datetime | None = None,
    harness: str | None = None,
    proxy_use: ProxyUse | Callable[[], ProxyUse] | None = None,
) -> CredentialMaterial:
    """A credential, turned into the environment a run needs.

    **The vault is the whole consumption path: this, `resolve_task_secrets` and
    `resolve_start_env`, all through `_runnable_secret`, and the plugin launches in
    `ge_worker`, which read it outside their transaction and stamp `last_used_at`
    themselves.** Reading
    `~/.codex-platform/auth.json` or the login keychain directly is a one-time import
    into the vault (`ge-ingest credentials import`), never a runtime fallback:
    a runner that can reach the operator's home directory produces runs whose
    recorded provenance is a guess about whose credential was on that machine.

    Every refusal is named, because they all surface to someone about to lose a
    run. An expired subscription token in particular is the one SPEC 5.3c never
    decided -- refresh is unspecified and deliberately not built (ticket 101
    spec gap 3), so this fails with a message that says what to do.
    """
    credential, secret, moment = await _runnable_secret(
        session, store, credential_id=credential_id, user_id=user_id, now=now
    )
    try:
        if credential.kind is CredentialKind.API_PROXY:
            resolved_use = proxy_use() if callable(proxy_use) else proxy_use
            material = proxy_material(credential, secret, harness, resolved_use)
        else:
            material = env_for(credential.provider, credential.kind, secret)
    except (CredentialNotMaterialisable, CredentialShapeRejected) as exc:
        raise CredentialUnusable(str(exc)) from exc
    except ValueError:
        raise CredentialUnusable(
            f"credential {credential.label!r} holds unreadable material; re-register it"
        ) from None

    await record_credential_use(session, credential.credential_id, moment, credential)
    await session.flush()
    return material


async def resolve_gateway_api_key(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    admitted_secret_ref: str | None = None,
    now: datetime | None = None,
) -> SecretStr:
    """Resolve a gateway-only key (CheaperInference, DeepSeek, 460) for LiteLLM
    without materializing Harbor env."""
    credential = await _read_credential_for_update(
        session, credential_id=credential_id, user_id=user_id
    )
    if admitted_secret_ref is not None and credential.secret_ref != admitted_secret_ref:
        raise CredentialUnusable(
            "the gateway key was replaced after this run was admitted; resubmit it"
        )
    moment = now or datetime.now(UTC)
    health = credential_health(credential, now=moment)
    if (
        credential.kind is not CredentialKind.API_KEY
        or credential.provider not in own_key_gateway_providers()
        or health not in RUNNABLE_HEALTH
    ):
        raise CredentialUnusable("gateway credential is not runnable")
    try:
        secret = await store.get(credential.secret_ref)
    except SecretNotFound as exc:
        raise CredentialUnusable("gateway credential material is unavailable") from exc
    await record_credential_use(session, credential.credential_id, moment, credential)
    await session.flush()
    return SecretStr(secret)


async def live_secrets(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    include_revoked: bool = False,
) -> list[str]:
    """Every live secret this user holds, for the artifact scrubber.

    The one function here that returns plaintext, named so that shows up in a
    grep. Its caller is the ingest path, which has to mask a user's credentials
    out of trial logs and trajectories -- and can only do that if it can see
    them. A secret whose material has gone missing is skipped rather than
    raising: failing an ingest because one revoked credential is unreadable
    would lose the artifacts entirely, which is strictly worse than masking one
    fewer value that is no longer valid anyway.

    `include_revoked` exists for the ingest path. Revoking is what a
    contributor does when they think a token leaked, and doing it while a job
    is running would otherwise remove that secret from the scrubber for the
    very artifacts most likely to contain it. Revocation destroys the material,
    so a revoked credential contributes nothing here in practice -- the flag
    covers the window where the row is marked and the file is not yet gone, and
    the residual race is recorded in the ticket.
    """
    credentials = await list_credentials(
        session, user_id=user_id, include_revoked=include_revoked
    )
    return await current_secrets(session, store, credentials)


def refusal_reason(exc: CredentialTooShort) -> str:
    """The scrubber's own words, for a 422 body.

    Passed through rather than reworded: SPEC 8.4j's reason is the useful part
    ("this would corrupt every artifact"), and a route that paraphrases it ends
    up saying "invalid credential", which teaches nobody anything.
    """
    return exc.reason


class TaskSecretMissing(Exception):
    """A task needs a saved secret the user has not saved, or cannot use."""


def _task_secret_entry(name: str, row: TaskSecretProvider) -> str:
    """What a user is told to save for the task-secret variable *name*."""
    label = provider_display_name(row.credential_provider)
    return f"{name} needs a {label} token; save one in Settings > Credentials"


def task_secret_choice(
    credentials: Sequence[UserCredential], name: str, row: TaskSecretProvider
) -> UserCredential:
    """The saved credential that fills *name* (default, else only live row), or
    `TaskSecretMissing` naming what to save."""
    candidates = [
        c
        for c in credentials
        if c.provider is row.credential_provider
        and c.kind in row.kinds
        and credential_health(c) in RUNNABLE_HEALTH
    ]
    if not candidates:
        raise TaskSecretMissing(_task_secret_entry(name, row))
    chosen = preferred_credential(candidates)
    if chosen is None:
        label = provider_display_name(row.credential_provider)
        raise TaskSecretMissing(
            f"{name}: more than one {label} token is saved; set one as default "
            "in Settings > Credentials"
        )
    return chosen


async def resolve_task_secrets(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    names: Collection[str],
) -> tuple[dict[str, str], set[UUID]]:
    """Saved values for the task-secret host variables *names* and the credentials
    they came from (default, else only live row), or `TaskSecretMissing`."""
    values: dict[str, str] = {}
    credential_ids: set[UUID] = set()
    for name in sorted(names):
        row = provider_for_env(name)
        if row is None:
            continue
        entry = _task_secret_entry(name, row)
        chosen = task_secret_choice(
            await list_credentials(session, user_id=user_id), name, row
        )
        try:
            row_used, secret, moment = await _runnable_secret(
                session, store, credential_id=chosen.credential_id, user_id=user_id
            )
        except CredentialUnusable as exc:
            raise TaskSecretMissing(f"{entry} ({exc})") from exc
        await record_credential_use(session, row_used.credential_id, moment, row_used)
        await session.flush()
        values[name] = secret
        credential_ids.add(chosen.credential_id)
    return values, credential_ids


def login_parts(credential: UserCredential) -> tuple[LoginPart, ...]:
    """What a saved login can put on one `.env` line: a proxy's address and key, another
    login's key, and nothing for an admin key, sign-in file or service credential."""
    if credential.kind is CredentialKind.API_PROXY:
        return ("address", "key")
    if (
        credential.kind is CredentialKind.ADMIN_KEY
        or sign_in_is_file(credential.provider, credential.kind)
        or _is_service_credential(credential)
    ):
        return ()
    return ("key",)


async def resolve_start_env(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    env: Mapping[str, Any],
    use: ProxyUse,
) -> tuple[dict[str, str], set[UUID]]:
    """Values for the names of a start.sh run's *env* that picked a saved login, and the
    logins used, or `TaskSecretMissing`. A private proxy's key is signed for *use*."""
    values: dict[str, str] = {}
    credential_ids: set[UUID] = set()
    picks: StartEnv = TypeAdapter(StartEnv).validate_python(env)
    for name, entry in picks.items():
        if not isinstance(entry, SavedLogin):
            continue
        try:
            credential, secret, moment = await _runnable_secret(
                session, store, credential_id=entry.credential, user_id=user_id
            )
            if _is_service_credential(credential):
                raise CredentialUnusable(
                    f"credential {credential.label!r} is a service credential and "
                    "cannot be passed into a job environment"
                )
            parts = login_parts(credential)
            if entry.part not in parts:
                # Review finding (an admin key is called a sign-in file) shown invalid:
                # `_runnable_secret` above refuses an admin key in its own words.
                why = "has no address" if parts else "is a sign-in file"
                raise CredentialUnusable(f"credential {credential.label!r} {why}")
            if entry.part == "address":
                values[name] = proxy_address(credential)
            elif credential.kind is CredentialKind.API_PROXY:
                # Review finding (no masker knows a private proxy's signed key) shown
                # invalid: the machine masks it by its text, the server by its shape.
                values[name] = proxy_key(credential, secret, use)
            else:
                # Review finding (a raw login reaches the package's own script) shown
                # invalid: by decision every login type is used as it is. The submitter
                # picks each one, and only the person who added the version may launch.
                values[name] = secret
            # As a save cleans it: a key saved before 2026-11-08 can end in a break.
            values[name] = without_stray_whitespace(values[name])
            if any(mark in values[name] for mark in "\r\n\0"):
                raise CredentialUnusable(
                    f"credential {credential.label!r} holds a line break or a NUL"
                )
        except (CredentialNotFound, CredentialForbidden) as exc:
            raise TaskSecretMissing(
                f"{name}: the saved login picked for it is not yours or was removed"
            ) from exc
        except (CredentialUnusable, CredentialShapeRejected) as exc:
            raise TaskSecretMissing(f"{name}: {exc}") from exc
        await record_credential_use(
            session, credential.credential_id, moment, credential
        )
        await session.flush()
        credential_ids.add(credential.credential_id)
    return values, credential_ids
