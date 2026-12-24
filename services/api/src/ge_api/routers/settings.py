"""User settings -- the credential vault over HTTP (SPEC 8.4j, R14).

Five routes and one rule that runs through all of them: **every operation is
scoped to the caller's own credentials, and admin is not an exception.**

That is a deliberate departure from `deps.require_capability`, where admins
hold every capability implicitly. Everywhere else that default is right -- it
stops a role list somebody forgot to extend from producing a page admins cannot
open. Here it is wrong in a way that would matter: a contributor's OAuth token
is their subscription, billed to their card, and BYO is only something a
reasonable person opts into if "an admin can read it" is false. So the scope
check is `user_id` equality with no `is_admin` branch, and `CredentialForbidden`
is a 403 rather than a 404 -- an admin who reaches for someone else's
credential gets told no, not told it does not exist.

Vault reads omit secrets. An authenticated review order carries its CLI login.
`POST /settings/api-keys` shows a new CLI key once and stores only its hash.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import partial
from pathlib import PurePosixPath
from typing import IO, Annotated
from urllib.parse import quote
from uuid import UUID
from weakref import WeakValueDictionary

import sqlalchemy as sa
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import iterate_in_threadpool

from ge_api.analysis_targets import AnalysisTarget, PluginLaunch
from ge_api.db.session import get_sessionmaker
from ge_api.db.tables import (
    Analysis,
    PluginRoleSettings,
    PluginSettings,
    TraceFolder,
    User,
    UserCredential,
    UserPluginPick,
    WorkflowDatabase,
)
from ge_api.db.tables.credentials import UserTailnet
from ge_api.db.tables.gateway_routes import GatewayCallDeletion
from ge_api.db.tables.identity import ApiKey
from ge_api.db.tables.task_qa import TaskQaSession
from ge_api.deps import (
    Admin,
    Contributor,
    CoreServices,
    CurrentUser,
    DbSession,
    DurableKeys,
    ModelCatalogs,
    SessionUser,
    Storage,
)
from ge_api.plugin_run_files import PluginRunFiles, RunFiles
from ge_api.profile_schemas import ProfileRead, ProfileWrite
from ge_api.routers.follow_origin_http import (
    follow_origin_http_error,
    follow_origin_read,
)
from ge_api.schemas import (
    AgentCatalogModelRead,
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyRead,
    CatalogRefreshRead,
    CliListingRead,
    CredentialModelsRead,
    CredentialModelsRefreshRead,
    CredentialOptionRead,
    CredentialUsageRead,
    FollowOriginRead,
    FollowOriginWrite,
    GatewayCallDeletionStatus,
    GatewayCallsSetting,
    PluginConversationFile,
    PluginConversationRead,
    PluginOrderRead,
    PluginOrderRequest,
    PluginOwnPickWrite,
    PluginPickWrite,
    PluginRoleRead,
    PluginRunRead,
    PluginSettingsRead,
    PluginSettingsWrite,
    TailnetRead,
    TailnetWrite,
    UsageBalanceRead,
    UsageWindowRead,
    UserCredentialCreate,
    UserCredentialRead,
    UserCredentialUpdate,
)
from ge_api.services.account_profile import write_account_profile
from ge_api.services.analyses import analysis_facts
from ge_api.services.api_keys import (
    ApiKeyLimited,
    ApiKeyRefused,
    ApiKeyWorkflowNotFound,
    issue_own_key,
    list_own_keys_with_gateway_access,
    revoke_own_key,
)
from ge_api.services.api_proxy import discover_proxy, store_proxy_catalog
from ge_api.services.credential_usage import (
    CredentialUsageReport,
    check_credential_usage,
    store_usage_reports,
    stored_usage_reports,
    usage_http_client,
)
from ge_api.services.credential_vault_options import (
    build_credential_options,
    credential_gateway_base_url,
)
from ge_api.services.credentials import (
    CredentialConflict,
    CredentialForbidden,
    CredentialNotFound,
    CredentialUnusable,
    CredentialValidationUnavailable,
    assign_admin_key,
    credential_health,
    list_credentials,
    lock_secret_registry,
    read_credential,
    read_current_secret,
    register_credential,
    reject_duplicate_credential,
    rename_credential,
    replace_credential_secret,
    revoke_credential,
    set_default_credential,
    set_stated_balance,
    unusable_reason,
    validate_credential_material,
)
from ge_api.services.follow_origin import (
    FollowOriginMissing,
    read_user_follow_origin,
    write_user_follow_origin,
)
from ge_api.services.gateway_call_deletion import request_call_deletion
from ge_api.services.gateway_cleanup import destroy_secret
from ge_api.services.model_catalogs import (
    credential_live_account_catalog,
    credential_models_catalog,
)
from ge_api.services.platform_catalogs import (
    PlatformCatalogUnavailable,
    gateway_providers,
    refresh_platform_catalogs,
)
from ge_api.services.plugin_cards import card_facts, role_clis
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    external_order,
    load,
    own_plugin_picks,
    picks_through_gateway,
    plugin_launch,
    plugin_role_settings,
    plugin_settings,
    save_own_pick,
    save_settings,
)
from ge_api.services.profile import read_profile, save_profile
from ge_api.services.se_key_access import grant_se_key
from ge_api.services.tailnets import check_tailnet, tailnet_key
from ge_api.services.task_qa import artifact_download, conversational_plugin
from ge_api.services.user_cli_models import listing_groups, request_sign_in_listings
from ge_cli_core.models.model_providers import (
    gateway_only_credential_providers,
)
from ge_cli_core.scrubber import (
    CredentialTooShort,
    fingerprint,
    require_credential_shape,
)
from ge_core.adapters.factory import Services
from ge_core.credentials.usage import StatedBalance
from ge_core.gcp_batch.objects import NamedObjectMissing
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialHealth,
    CredentialKind,
    CredentialProvider,
    CredentialShapeRejected,
    credential_source_for,
    provider_display_name,
    subscription_max_concurrency_default,
)
from ge_core.models.saved_key_routes import saved_key_route

# Shared with the worker and plugin_results (Codex, PR 883, shown invalid): the API
# already imports plugin_exec's names and limits; Harbor loads only inside functions.
from ge_core.plugin_exec import run_files
from ge_core.ports.identity import Principal
from ge_core.ports.model_gateway import ModelCatalog
from ge_core.ports.secrets import SecretStore
from ge_core.run_plugins import DEFAULT_ROLE, Plugin

router = APIRouter(prefix="/settings", tags=["settings"])

_VALIDATION_PROCESS_SLOTS = asyncio.Semaphore(4)
_VALIDATION_TENANT_SLOTS: WeakValueDictionary[str, asyncio.Semaphore] = (
    WeakValueDictionary()
)

#: Account listings at once on the process: with no slots, 39 lists together made
#: another person's read wait 664 ms, with them 187 (medians, 2026-12-24, STA-1545).
_LISTING_PROCESS_SLOTS = asyncio.Semaphore(4)
#: And per person, whose later lists wait here, not in the process's queue: there,
#: 13 of them kept another person's list waiting 268 ms, not 167 (same runs).
#: Review (one person's slow lists can fill the process) stands: no kind of key asks
#: its provider here, and another person is next; with 3, 13 lists took 447 ms, not 407.
_LISTINGS_PER_PERSON = 4
_LISTING_TENANT_SLOTS: WeakValueDictionary[str, asyncio.Semaphore] = (
    WeakValueDictionary()
)

#: One in-flight usage check per principal, since each asks the provider, and four
#: on the process.
_USAGE_PROCESS_SLOTS = asyncio.Semaphore(4)
_USAGE_TENANT_SLOTS: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()


async def _validate_registration_material(
    *,
    user_id: str,
    provider: CredentialProvider,
    kind: CredentialKind,
    secret: str,
    store: SecretStore,
    proxy_url: str | None = None,
    tailnet_id: UUID | None = None,
    auth_key: SecretStr | None = None,
) -> ModelCatalog | None:
    """One validation per user at a time, four per process; no verdict is kept."""
    tenant_slot = _VALIDATION_TENANT_SLOTS.setdefault(user_id, asyncio.Semaphore(1))
    async with tenant_slot, _VALIDATION_PROCESS_SLOTS:
        if kind is CredentialKind.API_PROXY:
            if not proxy_url:
                raise CredentialShapeRejected("Missing API proxy URL")
            return await discover_proxy(
                provider, proxy_url, secret, tailnet_id=tailnet_id, auth_key=auth_key
            )
        return await validate_credential_material(provider, kind, secret, store)


@router.get("/tailnets")
async def list_tailnets(
    principal: CurrentUser, session: DbSession
) -> list[TailnetRead]:
    """Return the caller's saved network names without any secrets."""
    rows = await session.scalars(
        sa.select(UserTailnet)
        .where(
            UserTailnet.user_id == principal.user_id, UserTailnet.revoked_at.is_(None)
        )
        .order_by(UserTailnet.label)
    )
    return [
        TailnetRead(tailnet_id=row.tailnet_id, label=row.label, saved_at=row.saved_at)
        for row in rows
    ]


async def _owned_tailnet(
    session: AsyncSession, user_id: str, tailnet_id: UUID
) -> UserTailnet:
    """Serialize key changes for the owner."""
    row = await session.scalar(
        sa.select(UserTailnet)
        .where(
            UserTailnet.user_id == user_id,
            UserTailnet.tailnet_id == tailnet_id,
            UserTailnet.revoked_at.is_(None),
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(404, "No such Tailscale key")
    return row


@router.post("/tailnets", status_code=201)
@router.put("/tailnets/{tailnet_id}", name="replace_tailnet")
async def save_tailnet(
    body: TailnetWrite,
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    tailnet_id: UUID | None = None,
) -> TailnetRead:
    """Save or rotate an owner's reusable auth key without copying it to proxy rows."""
    if (
        not body.label.strip()
        or not body.secret.startswith("tskey-auth-")
        or any(c.isspace() for c in body.secret)
    ):
        raise HTTPException(
            422, "Enter a name and a reusable, ephemeral Tailscale auth key"
        )
    await lock_secret_registry(session)
    row = (
        await _owned_tailnet(session, principal.user_id, tailnet_id)
        if tailnet_id
        else UserTailnet(user_id=principal.user_id)
    )
    existing = await session.scalar(
        sa.select(UserTailnet.tailnet_id).where(
            UserTailnet.user_id == principal.user_id,
            UserTailnet.label == body.label.strip(),
            UserTailnet.revoked_at.is_(None),
        )
    )
    if existing and existing != tailnet_id:
        raise HTTPException(409, "Choose a different name for this Tailscale key")
    previous = row.secret_ref
    row.label = body.label.strip()
    row.secret_ref = await services.secrets.put(body.secret)
    row.saved_at = datetime.now(UTC)
    session.add(row)
    await session.flush()
    result = TailnetRead(
        tailnet_id=row.tailnet_id, label=row.label, saved_at=row.saved_at
    )
    await session.commit()
    if previous:
        await destroy_secret(services.secrets, previous)
    return result


@router.delete("/tailnets/{tailnet_id}", status_code=204)
async def remove_tailnet(
    tailnet_id: UUID, principal: CurrentUser, session: DbSession, services: CoreServices
) -> Response:
    """Keep linked private proxies from silently switching to public networking."""
    await lock_secret_registry(session)
    row = await _owned_tailnet(session, principal.user_id, tailnet_id)
    linked = await session.scalar(
        sa.select(
            sa.exists().where(
                UserCredential.tailnet_id == tailnet_id,
                UserCredential.revoked_at.is_(None),
            )
        )
    )
    if linked:
        raise HTTPException(
            409, "Unlink or revoke the proxy credentials using this Tailscale key first"
        )
    workflows = await session.scalars(
        sa.select(TraceFolder.name)
        .where(
            sa.exists().where(
                WorkflowDatabase.workflow_id == TraceFolder.folder_id,
                WorkflowDatabase.tailnet_id == tailnet_id,
            )
        )
        .order_by(TraceFolder.name)
    )
    if names := ", ".join(workflows):
        raise HTTPException(
            409,
            "Remove the database connection that uses this Tailscale key, or give it "
            f"another key, in these workflows first: {names}",
        )
    row.revoked_at = datetime.now(UTC)
    ref = row.secret_ref
    await session.commit()
    await destroy_secret(services.secrets, ref)
    return Response(status_code=204)


@router.get(
    "/credential-options",
    response_model=list[CredentialOptionRead],
    summary="List credential paths supported by the server",
)
async def credential_options(
    _principal: CurrentUser, services: CoreServices
) -> list[CredentialOptionRead]:
    """The credential paths this deployment offers, each with the task variables it
    also fills."""
    return build_credential_options(
        cheaperinference_byok_enabled=services.settings.cheaperinference_byok_enabled
    )


def _usability(credential: UserCredential) -> tuple[CredentialHealth, str | None]:
    """This credential's health and, when it blocks a run, the reason.

    Both come from `services.credentials`, which is also what `resolve_for_run`
    gates on. That is the point of the indirection: a settings page reporting
    "valid" while the run path refuses the same credential is the bug this
    feature exists to prevent, and it is only impossible if there is one
    function.

    The reason string is rendered verbatim by the UI -- the same contract 102
    asks for on the agent roster, because "unavailable" with no reason is the
    exact support thread this feature is meant to remove.
    """
    health = credential_health(credential)
    if health in RUNNABLE_HEALTH:
        return health, None
    return health, unusable_reason(credential, health)


#: Stands for the SE key in a saved key's lines; its text is never kept.
SE_KEY_PLACEHOLDER = "<your SE key>"


def _gateway_env(
    credential: UserCredential, base_url: str | None
) -> dict[str, str] | None:
    """This saved key's gateway variables, for an API key a run could use (live and
    unexpired) that the gateway can serve."""
    if (
        base_url is None
        or credential_health(credential) not in RUNNABLE_HEALTH
        or credential.kind is not CredentialKind.API_KEY
    ):
        return None
    route = saved_key_route(credential.credential_id, credential.provider)
    if route is None:
        return None
    return route.client_env(
        base_url=base_url, name=credential.label, key=SE_KEY_PLACEHOLDER
    )


def _read(
    credential: UserCredential, *, gateway_base_url: str | None = None
) -> UserCredentialRead:
    health, reason = _usability(credential)
    return UserCredentialRead(
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
        proxy_url=credential.proxy_url,
        tailnet_id=credential.tailnet_id,
        label=credential.label,
        fingerprint=credential.fingerprint,
        hint=credential.hint,
        credential_source=credential_source_for(credential.kind),
        health=health,
        usable=reason is None,
        unusable_reason=reason,
        is_default=credential.is_default,
        created_at=credential.created_at,
        last_used_at=credential.last_used_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
        default_max_concurrency=(
            subscription_max_concurrency_default(credential.provider, credential.kind)
            if credential.kind is CredentialKind.OAUTH_SUBSCRIPTION
            else None
        ),
        gateway_env=_gateway_env(credential, gateway_base_url),
        lists_models=credential.kind is CredentialKind.API_PROXY
        or bool(listing_groups(credential.provider, credential.kind)),
        admin_credential_id=credential.admin_credential_id,
        stated_balance=credential.stated_balance,
        stated_balance_on=credential.stated_balance_on,
    )


def _stated(amount: Decimal | None, on: date | None) -> StatedBalance | None:
    """The entered balance a request carries; the schema already pairs the two."""
    return None if amount is None or on is None else StatedBalance(amount, on)


def _usage(report: CredentialUsageReport) -> CredentialUsageRead:
    """The wire form of one allowance. The report has no secret to copy."""
    read = report.read
    balance = read.balance
    spent = read.spent
    return CredentialUsageRead(
        credential_id=report.credential_id,
        status=read.status,
        detail=read.detail,
        windows=[
            UsageWindowRead(
                label=window.label,
                used_percent=window.used_percent,
                remaining_percent=window.remaining_percent,
                resets_at=window.resets_at,
            )
            for window in read.windows
        ],
        balance=(
            None
            if balance is None
            else UsageBalanceRead(
                amount=balance.amount,
                currency=balance.currency,
                label=balance.label,
            )
        ),
        spent=(
            None
            if spent is None
            else UsageBalanceRead(
                amount=spent.amount,
                currency=spent.currency,
                label=spent.label,
            )
        ),
        checked_at=report.checked_at,
    )


def _refuse_disabled_byok(
    provider: CredentialProvider, services: Services, kind: CredentialKind
) -> None:
    """409 for new custody of a gateway-only key while user-funded routing is off."""
    if (
        provider in gateway_only_credential_providers()
        and kind is not CredentialKind.API_PROXY
    ) and not services.settings.cheaperinference_byok_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{provider_display_name(provider)} user-funded routing is not enabled"
            ),
        )


@contextlib.contextmanager
def _material_refusals() -> Iterator[None]:
    """The statuses a refused secret gets, the same for add and replace."""
    try:
        yield
    except CredentialTooShort as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.reason
        ) from exc
    except (CredentialShapeRejected, CredentialUnusable) as exc:
        # 422: the request was well-formed and the value is wrong, and the
        # detail tells a person which file they reached for and what to mint.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except CredentialValidationUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except CredentialConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc


@router.get(
    "/credentials",
    response_model=list[UserCredentialRead],
    summary="List your own stored credentials",
)
async def list_user_credentials(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    include_revoked: bool = Query(
        False,
        description=(
            "Include revoked credentials. Kept so a past trial's provenance "
            "survives its credential, not so this list is a graveyard."
        ),
    ),
) -> list[UserCredentialRead]:
    """Metadata only. Not paginated, deliberately.

    Every other list endpoint returns a `Page` because an unbounded array is a
    denial of service with good intentions. This one is bounded by a human
    typing credentials into a settings page -- OpenRouter-style, a handful --
    and paginating it would make the settings screen ask for page two of three
    keys.
    """
    credentials = await list_credentials(
        session, user_id=principal.user_id, include_revoked=include_revoked
    )
    base_url = credential_gateway_base_url(services)
    return [_read(credential, gateway_base_url=base_url) for credential in credentials]


@router.get(
    "/credentials/usage",
    response_model=list[CredentialUsageRead],
    summary="Read the last allowance check stored for your own live credentials",
)
async def stored_user_credential_usage(
    principal: CurrentUser, session: DbSession
) -> list[CredentialUsageRead]:
    """The last click's answers, hidden for a credential whose secret has changed."""
    reports = await stored_usage_reports(session, user_id=principal.user_id)
    return [_usage(report) for report in reports]


@router.post(
    "/credentials/usage",
    response_model=list[CredentialUsageRead],
    summary="Check allowance on your own live credentials",
)
async def check_user_credential_usage(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
) -> list[CredentialUsageRead]:
    """One click for every live credential; the answers replace the stored ones."""
    # Review (2026-11-19), shown invalid: a limit on one user's waiting requests was
    # asked for. Code rule 12 bars a cap with no recorded incident, and ticket 41
    # removed the 30-a-minute window for that reason; waiters queue on the slot
    # below, so one user still runs one provider check at a time.
    tenant_slot = _USAGE_TENANT_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(1)
    )
    async with tenant_slot, _USAGE_PROCESS_SLOTS, usage_http_client() as http:
        reports = await check_credential_usage(
            session,
            services.secrets,
            user_id=principal.user_id,
            http=http,
        )
    await store_usage_reports(session, reports, user_id=principal.user_id)
    await session.commit()
    return [_usage(report) for report in reports]


@router.post(
    "/credentials",
    response_model=UserCredentialRead,
    status_code=status.HTTP_201_CREATED,
    summary="Store a provider credential",
)
async def create_user_credential(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    body: UserCredentialCreate,
) -> UserCredentialRead:
    """Register a credential against the caller. The response never echoes it.

    A short secret is a **422 naming the scrubber**, not a generic validation
    error, because the reason is the useful part: SPEC 8.4j documents Harbor's
    scrubber corrupting every artifact containing a short credential's value,
    and a contributor told "invalid credential" would reasonably retype the
    same thing.
    """
    _refuse_disabled_byok(body.provider, services, body.kind)
    with _material_refusals():
        # The local artifact-safety rule precedes provider I/O. Besides keeping
        # the documented 422 stable, invalid material never leaves this process.
        require_credential_shape(body.secret)
        salt = services.settings.secrets.fingerprint_salt
        await reject_duplicate_credential(
            session,
            user_id=principal.user_id,
            provider=body.provider,
            secret=body.secret,
            salt=salt,
        )
        # The provider call must not hold a pool connection; nothing is written yet,
        # so ending the read transaction here gives up nothing.
        auth_key = await tailnet_key(
            session, services.secrets, principal.user_id, body.tailnet_id
        )
        await session.commit()
        listed = await _validate_registration_material(
            tailnet_id=body.tailnet_id,
            auth_key=auth_key.secret if auth_key else None,
            user_id=principal.user_id,
            provider=body.provider,
            kind=body.kind,
            proxy_url=body.proxy_url,
            secret=body.secret,
            store=services.secrets,
        )
        credential = await register_credential(
            session,
            services.secrets,
            user_id=principal.user_id,
            provider=body.provider,
            kind=body.kind,
            label=body.label,
            secret=body.secret,
            salt=salt,
            expires_at=body.expires_at,
            admin_credential_id=body.admin_credential_id,
            stated=_stated(body.stated_balance, body.stated_balance_on),
            listed=listed,
            tailnet_id=body.tailnet_id,
            tailnet_ref=auth_key.ref if auth_key else None,
        )
    return _read(credential)


@router.put(
    "/credentials/{credential_id}/default",
    response_model=UserCredentialRead,
    summary="Make a credential the default for its provider path",
)
async def default_user_credential(
    principal: CurrentUser, session: DbSession, credential_id: UUID
) -> UserCredentialRead:
    try:
        credential = await set_default_credential(
            session, credential_id=credential_id, user_id=principal.user_id
        )
    except CredentialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    except CredentialForbidden as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN) from exc
    except CredentialUnusable as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return _read(credential)


@router.get(
    "/credentials/{credential_id}",
    response_model=UserCredentialRead,
    summary="Read one of your own credentials",
)
async def get_user_credential(
    principal: CurrentUser, session: DbSession, credential_id: UUID
) -> UserCredentialRead:
    """Metadata for one credential, owner only -- see the module docstring."""
    try:
        credential = await read_credential(
            session, credential_id=credential_id, user_id=principal.user_id
        )
    except CredentialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "a credential belongs to the user who registered it; admin does "
                "not imply access to it"
            ),
        ) from exc
    return _read(credential)


@router.get(
    "/credentials/{credential_id}/models",
    response_model=CredentialModelsRead,
    summary="List one of your own credentials' priced account catalog",
)
async def get_credential_models(
    principal: CurrentUser,
    session: DbSession,
    catalogs: ModelCatalogs,
    credential_id: UUID,
) -> CredentialModelsRead:
    """The BYOK picker's per-credential listing (424): fetched once per
    credential instead of embedded per agent in the roster."""
    tenant_slot = _LISTING_TENANT_SLOTS.setdefault(
        principal.user_id, asyncio.Semaphore(_LISTINGS_PER_PERSON)
    )
    # Queue before the first read: a parked request holds no pool connection
    # (Codex security, PR 423 r6); the session checks one out lazily.
    async with tenant_slot, _LISTING_PROCESS_SLOTS:
        try:
            credential = await read_credential(
                session, credential_id=credential_id, user_id=principal.user_id
            )
        except CredentialNotFound as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
        except CredentialForbidden as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    "a credential belongs to the user who registered it; admin "
                    "does not imply access to it"
                ),
            ) from exc
        catalog = await credential_models_catalog(session, catalogs, credential)
        live_account_catalog = credential_live_account_catalog(
            session, catalogs, credential
        )
    return CredentialModelsRead(
        items=[
            AgentCatalogModelRead.model_validate(model, from_attributes=True)
            for model in catalog.models
        ],
        total=len(catalog.models),
        live_account_catalog=live_account_catalog,
        freshness=catalog.freshness,
        reason=catalog.reason,
        observed_at=catalog.observed_at,
        fresh_until=catalog.fresh_until,
        stale_until=catalog.stale_until,
    )


@router.post(
    "/credentials/{credential_id}/models/refresh",
    response_model=CredentialModelsRefreshRead,
    summary="List again each model list one of your own sign-ins belongs to",
)
async def refresh_credential_models(
    services: CoreServices,
    principal: CurrentUser,
    session: DbSession,
    credential_id: UUID,
) -> CredentialModelsRefreshRead:
    """Ask the main VM to list each group this sign-in belongs to, with it first; a
    good list serves until the new one lands, and a revoked sign-in asks nothing."""
    try:
        credential = await read_credential(
            session, credential_id=credential_id, user_id=principal.user_id
        )
    except CredentialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "a credential belongs to the user who registered it; admin "
                "does not imply access to it"
            ),
        ) from exc
    if credential.kind is CredentialKind.API_PROXY and credential.revoked_at is None:
        with _material_refusals():
            ref, secret = await read_current_secret(
                session, services.secrets, credential
            )
            if ref != credential.secret_ref:
                raise HTTPException(409, "The API proxy changed. Refresh models again.")
            url = credential.proxy_url or ""
            provider = credential.provider
            tailnet_id = credential.tailnet_id
            auth_key = await tailnet_key(
                session, services.secrets, principal.user_id, tailnet_id
            )
            await session.commit()
            listing = await _validate_registration_material(
                user_id=principal.user_id,
                provider=provider,
                kind=CredentialKind.API_PROXY,
                proxy_url=url,
                tailnet_id=tailnet_id,
                auth_key=auth_key.secret if auth_key else None,
                secret=secret,
                store=services.secrets,
            )
            assert listing is not None
            await session.refresh(credential, with_for_update=True)
            if (
                credential.revoked_at
                or credential.secret_ref != ref
                or credential.proxy_url != url
                or credential.tailnet_id != tailnet_id
            ):
                raise HTTPException(409, "The API proxy changed while listing models")
            if tailnet_id and auth_key:
                await check_tailnet(
                    session, principal.user_id, tailnet_id, auth_key.ref
                )
            store_proxy_catalog(credential, listing)
            await session.flush()
            return CredentialModelsRefreshRead(requested=[])
    # Review (2026-11-19), shown invalid: refreshes queue on the row lock, held for one
    # read, a database_now and a flush with no provider or VM call, until this request
    # commits. Bounding waiters is a cap with no incident (Code rule 12); skip_locked
    # would answer with nothing queued while another refresh is mid-write.
    queued = (
        []
        if credential.revoked_at is not None
        else await request_sign_in_listings(
            session,
            user_id=principal.user_id,
            credential_id=credential.credential_id,
            provider=credential.provider,
            kind=credential.kind,
        )
    )
    return CredentialModelsRefreshRead(
        requested=[
            CliListingRead(harness=harness, version=version)
            for harness, version in queued
        ]
    )


# Operation id follows the handler (was renameUserCredential): nothing generates
# a client from it (web/src/data/client.ts is hand-written), and the path and body
# are unchanged.
@router.patch(
    "/credentials/{credential_id}",
    response_model=UserCredentialRead,
    summary="Rename one of your own credentials or replace its secret",
)
async def update_user_credential(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
    body: UserCredentialUpdate,
) -> UserCredentialRead:
    """Edit in place: the id, default flag and history stay.

    A new secret meets every refusal `POST` applies, in the same order."""
    try:
        credential = await read_credential(
            session, credential_id=credential_id, user_id=principal.user_id
        )
    except CredentialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "a credential belongs to the user who registered it; admin does "
                "not imply access to it"
            ),
        ) from exc
    if body.proxy_url is not None and credential.kind is not CredentialKind.API_PROXY:
        raise HTTPException(422, "Only an API proxy takes a URL")
    if (
        credential.kind is CredentialKind.API_PROXY
        and body.secret is not None
        and not body.proxy_url
    ):
        raise HTTPException(422, "Supply the proxy URL with the new key")
    tailnet_id = body.tailnet_id
    if (
        credential.kind is CredentialKind.API_PROXY
        and "tailnet_id" not in body.model_fields_set
    ):
        tailnet_id = credential.tailnet_id
    replaced: str | None = None
    if body.secret is not None:
        # Only a new secret is refused on a revoked row; renaming one stays allowed,
        # as the rename endpoint this PATCH replaced always allowed it.
        if credential.revoked_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=unusable_reason(credential, CredentialHealth.REVOKED),
            )
        salt = services.settings.secrets.fingerprint_salt
        # The stored secret again changes nothing; skip the replacement-only checks.
        # Unlocked on purpose: an edit landing after this read is the same outcome as
        # that edit running second, and a real replacement re-checks under its locks.
        if fingerprint(body.secret, salt=salt) != credential.fingerprint or (
            body.proxy_url
            and (
                body.proxy_url != credential.proxy_url
                or credential.tailnet_id != tailnet_id
            )
        ):
            _refuse_disabled_byok(credential.provider, services, credential.kind)
            with _material_refusals():
                require_credential_shape(body.secret)
                await reject_duplicate_credential(
                    session,
                    user_id=principal.user_id,
                    provider=credential.provider,
                    secret=body.secret,
                    salt=salt,
                    excluding=credential_id,
                )
                # As in POST: no pool connection waits on the provider call.
                auth_key = await tailnet_key(
                    session, services.secrets, principal.user_id, tailnet_id
                )
                await session.commit()
                listed = await _validate_registration_material(
                    tailnet_id=tailnet_id,
                    auth_key=auth_key.secret if auth_key else None,
                    user_id=principal.user_id,
                    provider=credential.provider,
                    kind=credential.kind,
                    proxy_url=body.proxy_url,
                    secret=body.secret,
                    store=services.secrets,
                )
                credential, replaced = await replace_credential_secret(
                    session,
                    services.secrets,
                    credential_id=credential_id,
                    user_id=principal.user_id,
                    secret=body.secret,
                    salt=salt,
                    listed=listed,
                    tailnet_id=tailnet_id,
                    tailnet_ref=auth_key.ref if auth_key else None,
                )
    if "admin_credential_id" in body.model_fields_set:
        with _material_refusals():
            credential = await assign_admin_key(
                session,
                credential_id=credential_id,
                user_id=principal.user_id,
                admin_credential_id=body.admin_credential_id,
            )
    if "stated_balance" in body.model_fields_set:
        with _material_refusals():
            credential = await set_stated_balance(
                session,
                credential_id=credential_id,
                user_id=principal.user_id,
                stated=_stated(body.stated_balance, body.stated_balance_on),
            )
    if body.label is not None:
        with _material_refusals():
            credential = await rename_credential(
                session,
                credential_id=credential_id,
                user_id=principal.user_id,
                label=body.label,
            )
    # As the endpoint edit does: commit, then destroy the blob nothing points at.
    await session.commit()
    if replaced is not None:
        await destroy_secret(services.secrets, replaced)
    return _read(credential)


@router.delete(
    "/credentials/{credential_id}",
    response_model=UserCredentialRead,
    summary="Revoke a credential",
)
async def delete_user_credential(
    principal: CurrentUser,
    session: DbSession,
    services: CoreServices,
    credential_id: UUID,
) -> UserCredentialRead:
    """Destroy the material, keep the row.

    `DELETE` returns the revoked row rather than 204, because the row still
    exists -- a `cost_attribution` entry for a past trial has to stay joinable
    to it, or "how was this trajectory produced?" stops being answerable a year
    from now. Returning it is also how the client learns `revoked_at` without a
    second request.
    """
    try:
        credential = await revoke_credential(
            session,
            credential_id=credential_id,
            user_id=principal.user_id,
        )
    except CredentialNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
    except CredentialForbidden as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "a credential belongs to the user who registered it; admin does "
                "not imply access to it"
            ),
        ) from exc
    # Commit the revoke, then destroy the blob; a failed delete leaves a revoked row
    # whose blob the next DELETE or the gateway cleanup removes.
    await session.commit()
    await destroy_secret(services.secrets, credential.secret_ref)
    return _read(credential)


@router.post(
    "/credentials/catalogs/refresh",
    response_model=CatalogRefreshRead,
    summary="Refresh a provider's stored model list now",
    responses={
        409: {"description": "The named provider has no refreshable catalog."},
        502: {"description": "A stored public list could not be fetched."},
    },
)
async def refresh_credential_catalog(
    request: Request,
    principal: Admin,
    catalogs: ModelCatalogs,
    services: CoreServices,
    provider: str | None = Query(
        None,
        description="A provider id with a stored list or a gateway listing, e.g. "
        "`openai`, `google`; omitted refreshes every one. With no LiteLLM proxy set, "
        "gateway listings are skipped, and a named gateway provider answers 502.",
    ),
) -> CatalogRefreshRead:
    """Drop each gateway's cached listing (191), store each public list, and store each
    gateway listing if a proxy is set; admin only: a public list spends shared quota."""
    del principal
    if provider is not None and provider not in catalogs.providers:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    stored = (pid for pid in catalogs.stored_provider_ids() if provider in (None, pid))
    cleared = tuple(dict.fromkeys((*catalogs.clear_cache(provider), *stored)))
    # Review (a gateway provider answers 200 with `cleared=[]` when no proxy is wired)
    # does not hold: with no proxy wired the refresh below answers 502 naming the
    # missing gateway, and with one it names each gateway it stored.
    # Review (409 for a named direct provider with no platform key, once a 200) does not
    # hold: it has no stored list or cache to refresh, the case the 409 states.
    # Review (the `provider` text omits cache-only providers) does not hold: only a
    # stored or gateway row has a cache; a row with neither is refused with the 409.
    if provider is not None and not cleared and provider not in gateway_providers():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"provider {provider!r} has no refreshable catalog",
        )
    sessions = getattr(request.app.state, "sessionmaker", None) or get_sessionmaker()
    try:
        await refresh_platform_catalogs(
            sessions,
            catalogs,
            None if provider is None else (provider,),
            proxy=services.litellm_proxy,
        )
    except PlatformCatalogUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)
        ) from exc
    gateways = (
        pid
        for pid in gateway_providers()
        if provider in (None, pid) and services.litellm_proxy is not None
    )
    return CatalogRefreshRead(cleared=list(dict.fromkeys((*cleared, *gateways))))


def _key_read(
    row: ApiKey, key_prefix: str, *, reaches_models: bool = False
) -> ApiKeyRead:
    """One key for Settings, its visible start built from the deployment's prefix."""
    return ApiKeyRead(
        prefix=row.prefix,
        starts_with=f"{key_prefix}{row.prefix}",
        label=row.label,
        workflow_id=row.workflow_id,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        expires_at=row.expires_at,
        revoked_at=row.revoked_at,
        reaches_models=reaches_models,
    )


@router.get(
    "/api-keys",
    response_model=list[ApiKeyRead],
    summary="Your own API keys, newest first",
)
async def read_api_keys(
    principal: SessionUser, session: DbSession, services: CoreServices
) -> list[ApiKeyRead]:
    """Prefixes, names, dates and workflow link; a secret is shown once, at creation."""
    key_prefix = services.settings.identity.api_key_prefix
    return [
        _key_read(row, key_prefix, reaches_models=reaches_models)
        for row, reaches_models in await list_own_keys_with_gateway_access(
            session, principal.user_id
        )
    ]


@router.post(
    "/api-keys",
    response_model=ApiKeyCreated,
    status_code=status.HTTP_201_CREATED,
    summary="Create an API key for the CLI",
)
async def create_api_key(
    principal: SessionUser,
    session: DbSession,
    services: CoreServices,
    body: ApiKeyCreate,
    durable_keys: DurableKeys,
    _pusher: Contributor,
) -> ApiKeyCreated:
    """Session, OIDC and push-capable roles only; rate-limited, audited (ADR-0013)."""
    if not durable_keys:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "API keys need OIDC sign-in; this deployment signs in with "
                "dev_header, which never reads stored keys"
            ),
        )
    # A workflow's key lasts until revoked, so its traces never stop on a date. Review
    # (end it when its workflow goes) does not hold: ADR-0079 keeps such a key working.
    expires_in_days = None if body.workflow_id is not None else body.expires_in_days
    try:
        row, key = await issue_own_key(
            session,
            principal.user_id,
            key_prefix=services.settings.identity.api_key_prefix,
            label=body.label,
            expires_in_days=expires_in_days,
            workflow_id=body.workflow_id,
        )
    except ApiKeyWorkflowNotFound as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except ApiKeyLimited as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)
        ) from exc
    except ApiKeyRefused as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)
        ) from exc
    created = _key_read(row, services.settings.identity.api_key_prefix)
    prefix = row.prefix
    # Commit before the secret is sent; the request's own commit runs after it.
    await session.commit()
    reaches = await grant_se_key(
        session,
        services.gateway_route_lifecycle,
        prefix=prefix,
        user_id=principal.user_id,
        key=key,
        expires_in_days=expires_in_days,
        byok_enabled=services.settings.cheaperinference_byok_enabled,
    )
    return ApiKeyCreated(
        key=key,
        api_key=created.model_copy(update={"reaches_models": reaches}),
        reaches_models=reaches,
        # Only where a key can reach models; the page reads a URL with none as failed.
        gateway_base_url=credential_gateway_base_url(services),
    )


@router.delete(
    "/api-keys/{prefix}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke one of your API keys",
)
async def delete_api_key(
    principal: SessionUser, session: DbSession, prefix: str
) -> None:
    """404 for a key that is not the caller's or is already revoked."""
    if not await revoke_own_key(session, principal.user_id, prefix):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"no live key {prefix!r}"
        )
    await session.commit()  # before 204, for the same reason as create


def _own_profile(row: User | None) -> ProfileRead:
    """The caller's profile, or 404 when the caller has no account row."""
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="this account has no profile"
        )
    return ProfileRead.model_validate(row)


@router.get(
    "/gateway-calls",
    response_model=GatewayCallsSetting,
    summary="Whether your gateway calls are kept as records",
)
async def read_gateway_calls(
    principal: CurrentUser, session: DbSession
) -> GatewayCallsSetting:
    """The caller's own switch; on for anyone who never changed it."""
    record = await session.scalar(
        sa.select(User.record_gateway_calls).where(User.user_id == principal.user_id)
    )
    return GatewayCallsSetting(record=record is not False)


# CurrentUser like the profile write (review 2026-11-11): the switch is the person's
# own analysis setting; only minting and revoking keys require a browser session.
@router.put(
    "/gateway-calls",
    response_model=GatewayCallsSetting,
    summary="Keep, or stop keeping, a record of your gateway calls",
    responses={404: {"description": "The caller has no account row"}},
)
async def write_gateway_calls(
    principal: CurrentUser, session: DbSession, body: GatewayCallsSetting
) -> GatewayCallsSetting:
    """The row's trigger asks the worker to carry a change to the gateway in this
    commit; records already kept stay either way."""
    saved = await session.scalar(
        sa.update(User)
        .where(User.user_id == principal.user_id)
        .values(record_gateway_calls=body.record)
        .returning(User.user_id)
    )
    if saved is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="this account has no profile"
        )
    await write_account_profile(
        session, principal.user_id, record_gateway_calls=body.record
    )
    await session.commit()
    return body


# Review (#3878), shown invalid: test_call_record_deletion.py in worker/tests
# asserts both handlers' generations, including a missing and settled GET row.
@router.get(
    "/gateway-calls/deletion",
    response_model=GatewayCallDeletionStatus,
    summary="Status of your gateway call-record deletion",
)
async def read_gateway_call_deletion(
    principal: CurrentUser, session: DbSession
) -> GatewayCallDeletionStatus:
    """Read only the caller's durable deletion request."""
    request = await session.get(GatewayCallDeletion, principal.user_id)
    return GatewayCallDeletionStatus(
        requested=request is not None,
        pending=bool(request and request.pending),
        generation=request.generation if request is not None else None,
    )


@router.post(
    "/gateway-calls/deletion",
    response_model=GatewayCallDeletionStatus,
    summary="Delete your saved gateway call records",
    responses={404: {"description": "The caller has no account row"}},
)
async def delete_gateway_calls(
    principal: CurrentUser, session: DbSession
) -> GatewayCallDeletionStatus:
    """Ask the worker to remove the caller's records kept through this request."""
    owner = await session.scalar(
        sa.select(User.user_id).where(User.user_id == principal.user_id)
    )
    if owner is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="this account has no profile"
        )
    generation = await request_call_deletion(
        session, principal.user_id, datetime.now(UTC)
    )
    await session.commit()
    return GatewayCallDeletionStatus(
        requested=True, pending=True, generation=generation
    )


@router.get(
    "/follow-origin",
    response_model=FollowOriginRead,
    summary="Your account-wide follow-origin setting",
    responses={404: {"description": "The caller has no account row"}},
)
async def get_own_follow_origin(
    principal: CurrentUser, session: DbSession
) -> FollowOriginRead:
    """Stored override (`null` until set) and effective mode (`manual` by default)."""
    try:
        state = await read_user_follow_origin(session, principal)
    except FollowOriginMissing as exc:
        raise follow_origin_http_error(exc) from exc
    return follow_origin_read(state)


# Review finding shown invalid: this route is API-only with no page showing or
# setting follow-origin, and the in-app guides describe pages.
@router.put(
    "/follow-origin",
    response_model=FollowOriginRead,
    summary="Set or clear your account-wide follow-origin mode",
    responses={404: {"description": "The caller has no account row"}},
)
async def put_own_follow_origin(
    principal: CurrentUser, session: DbSession, body: FollowOriginWrite
) -> FollowOriginRead:
    """Save `manual` or `auto`, or `null` to reset to the default `manual` mode."""
    try:
        state = await write_user_follow_origin(session, principal, body.follow_origin)
    except FollowOriginMissing as exc:
        raise follow_origin_http_error(exc) from exc
    await session.commit()
    return follow_origin_read(state)


@router.get(
    "/profile",
    response_model=ProfileRead,
    summary="Your own profile",
    responses={404: {"description": "The caller has no account row"}},
)
async def read_own_profile(principal: CurrentUser, session: DbSession) -> ProfileRead:
    """A database read only: the shell calls this on every page."""
    return _own_profile(await read_profile(session, principal.user_id))


@router.put(
    "/profile",
    response_model=ProfileRead,
    summary="Replace your own profile",
    responses={404: {"description": "The caller has no account row"}},
)
async def write_own_profile(
    principal: CurrentUser, session: DbSession, body: ProfileWrite
) -> ProfileRead:
    """The caller's own row only; the email and the display name are not accepted."""
    return _own_profile(await save_profile(session, principal.user_id, body))


def _role_reads(
    found: Plugin,
    saved: Mapping[str, PluginRoleSettings | UserPluginPick],
    credentials: Mapping[UUID, UserCredential],
) -> list[PluginRoleRead]:
    """A plugin's declared roles with their saved picks; an unsaved role shows empty."""
    reads = []
    for spec in found.manifest.roles:
        row = saved.get(spec.name)
        credential = (
            credentials.get(row.credential_id) if row and row.credential_id else None
        )
        reads.append(
            PluginRoleRead(
                role=spec.name,
                clis=role_clis(found, spec.harnesses),
                agent=row.agent if row else None,
                model=row.model if row else None,
                credential_id=row.credential_id if row else None,
                agent_options=row.agent_options if row else {},
                picked_model=row.picked_model if row else None,
                gateway="litellm"
                if row and picks_through_gateway(row.agent, credential)
                else None,
            )
        )
    return reads


def _plugin_read(
    found: Plugin,
    row: PluginSettings | None,
    picked: PluginSettings | UserPluginPick | None,
    credential: UserCredential | None = None,
    roles: list[PluginRoleRead] | None = None,
) -> PluginSettingsRead:
    """One shipped plugin's card: *row* holds its switch and *picked* its pick; an
    unsaved plugin shows the defaults."""
    return PluginSettingsRead(
        **card_facts(found),
        roles=roles or [],
        launch=plugin_launch(found, row),
        agent=picked.agent if picked else None,
        model=picked.model if picked else None,
        credential_id=picked.credential_id if picked else None,
        agent_options=picked.agent_options if picked else {},
        picked_model=picked.picked_model if picked else None,
        updated_at=picked.updated_at if picked else None,
        gateway="litellm"
        if picked and picks_through_gateway(picked.agent, credential)
        else None,
    )


async def _plugin_cards(
    session: AsyncSession,
    principal: Principal,
    found: Sequence[tuple[Plugin, PluginSettings | None]],
) -> list[PluginSettingsRead]:
    """Each plugin's card as *principal* sees it: their own pick on a plugin open to
    everyone, the pick saved on the card otherwise."""
    names = [item.name for item, _ in found]
    saved = await plugin_role_settings(session, names)
    mine = await own_plugin_picks(session, principal.user_id, names)
    shown: list[
        tuple[
            Plugin,
            PluginSettings | None,
            Mapping[str, PluginRoleSettings | UserPluginPick],
            PluginSettings | UserPluginPick | None,
        ]
    ] = []
    for item, row in found:
        if plugin_launch(item, row) == PluginLaunch.EVERYONE:
            shown.append(
                (item, row, mine[item.name], mine[item.name].get(DEFAULT_ROLE))
            )
        else:
            shown.append((item, row, saved[item.name], row))
    ids = [picked.credential_id for *_, picked in shown if picked]
    ids += [role.credential_id for _, _, roles, _ in shown for role in roles.values()]
    credentials = {
        credential.credential_id: credential
        for credential in await session.scalars(
            sa.select(UserCredential).where(
                UserCredential.credential_id.in_([id_ for id_ in ids if id_])
            )
        )
    }
    return [
        _plugin_read(
            item,
            row,
            picked,
            credentials.get(picked.credential_id)
            if picked and picked.credential_id
            else None,
            _role_reads(item, roles, credentials),
        )
        for item, row, roles, picked in shown
    ]


@router.get(
    "/plugins",
    response_model=list[PluginSettingsRead],
    summary="Every in-app plugin with its admin settings",
)
async def list_plugin_settings(
    principal: Admin, session: DbSession, services: CoreServices
) -> list[PluginSettingsRead]:
    """Admins only: who may launch each plugin, and its agent, model and credential."""
    return await _plugin_cards(session, principal, await plugin_settings(session))


@router.get(
    "/plugins/mine",
    response_model=list[PluginSettingsRead],
    summary="The plugins open to everyone, with the caller's own pick",
)
async def list_own_plugin_picks(
    principal: CurrentUser, session: DbSession
) -> list[PluginSettingsRead]:
    """Any user: the plugins they run on their own credential, and what they picked."""
    found = [
        (item, row)
        for item, row in await plugin_settings(session)
        if plugin_launch(item, row) == PluginLaunch.EVERYONE
    ]
    return await _plugin_cards(session, principal, found)


def _source_scoped_diagnostics(row: Analysis) -> bool:
    """Private runs and derived comparisons retain their report source authorization."""
    # Review (2026-11-28): reading the launch stamp is enough. A run turns owner-only
    # only in `prepare_trial_analysis`, before it has a trial a report could read.
    return (
        row.owner_only
        or row.target_kind in {AnalysisTarget.REFINEMENT, AnalysisTarget.COMPARISON}
        or row.skill_overlay_id is not None
    )


async def _plugin_run(
    session: AsyncSession, analysis_id: UUID, principal: Admin
) -> Analysis:
    """The plugin run *analysis_id* names; 404 for an upload or a missing one."""
    row = await session.get(Analysis, analysis_id)
    if row is None or row.agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such plugin run")
    if _source_scoped_diagnostics(row):
        facts = await analysis_facts(session, [row], principal)
        if row.analysis_id not in facts.readable:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such plugin run")
    return row


def _parse_plugin_cursor(raw: str | None) -> tuple[datetime, UUID] | None:
    """Parse '<iso-timestamp>|<uuid>' keyset cursor for plugin lists, or raise 422."""
    if raw is None:
        return None
    stamp, sep, raw_id = raw.partition("|")
    if not sep:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cursor must be '<created_at>|<id>'",
        )
    try:
        created_at = datetime.fromisoformat(stamp)
        row_id = UUID(raw_id)
        if created_at.tzinfo is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="cursor timestamp must include a timezone offset",
            )
        created_at = created_at.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="cursor must be '<created_at>|<id>'",
        ) from exc
    return created_at, row_id


@router.get(
    "/plugins/{name}/runs",
    response_model=list[PluginRunRead],
    summary="A plugin's recent runs, newest first",
)
async def list_plugin_runs(
    principal: Admin,
    session: DbSession,
    name: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[
        str | None,
        Query(description="Cursor '<created_at>|<analysis_id>' from a previous page"),
    ] = None,
) -> list[PluginRunRead]:
    """Admin diagnostics retain owner/source authorization for private artifacts."""
    before = _parse_plugin_cursor(cursor)
    base_query = sa.select(Analysis).where(
        Analysis.producer.startswith(f"{name}@", autoescape=True),
        Analysis.agent.is_not(None),
        sa.or_(
            sa.and_(
                Analysis.target_kind != AnalysisTarget.REFINEMENT,
                Analysis.skill_overlay_id.is_(None),
            ),
            Analysis.submitted_by == principal.user_id,
        ),
    )
    query = (
        base_query.where(sa.tuple_(Analysis.created_at, Analysis.analysis_id) < before)
        if before is not None
        else base_query
    )
    page_size = max(limit, 50)
    result: list[PluginRunRead] = []
    while len(result) < limit:
        rows = list(
            await session.scalars(
                query.order_by(
                    Analysis.created_at.desc(), Analysis.analysis_id.desc()
                ).limit(page_size)
            )
        )
        if not rows:
            break
        scoped = [row for row in rows if _source_scoped_diagnostics(row)]
        facts = await analysis_facts(session, scoped, principal) if scoped else None
        for row in rows:
            if _source_scoped_diagnostics(row) and (
                facts is None or row.analysis_id not in facts.readable
            ):
                continue
            result.append(
                PluginRunRead(
                    analysis_id=row.analysis_id,
                    target_kind=row.target_kind,
                    status=row.status,
                    producer=row.producer,
                    model=row.model,
                    error=row.error,
                    created_at=row.created_at,
                )
            )
            if len(result) == limit:
                break
        if len(rows) < page_size:
            break
        last = rows[-1]
        query = base_query.where(
            sa.tuple_(Analysis.created_at, Analysis.analysis_id)
            < (last.created_at, last.analysis_id)
        )
    return result


@router.get(
    "/plugins/runs/{analysis_id}/files",
    response_model=list[str],
    summary="The files a plugin run kept: its result and every trace",
)
async def list_plugin_run_files(
    principal: Admin, session: DbSession, files: PluginRunFiles, analysis_id: UUID
) -> list[str]:
    """Admins only: paths under the run's folder, in name order; none before it ends."""
    await _plugin_run(session, analysis_id, principal)
    if files is None:
        return []
    prefix = run_files(analysis_id)
    return [name.removeprefix(prefix) async for name in files.names(prefix)]


@router.get(
    "/plugins/runs/{analysis_id}/files/{path:path}",
    summary="Download one file a plugin run kept",
    response_class=StreamingResponse,
)
async def download_plugin_run_file(
    principal: Admin,
    session: DbSession,
    files: PluginRunFiles,
    analysis_id: UUID,
    path: str,
) -> StreamingResponse:
    """Admins only: the file streamed as an attachment, never read whole."""
    await _plugin_run(session, analysis_id, principal)
    if files is None or not _inside_folder(path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file")
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    try:
        handle = await asyncio.to_thread(files.open_read, run_files(analysis_id) + path)
    except NamedObjectMissing as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file") from exc

    def chunks() -> Iterator[bytes]:
        """The file 1 MiB at a time, closed once read."""
        with handle:
            yield from iter(lambda: handle.read(1024 * 1024), b"")

    filename = quote(f"{analysis_id}-{PurePosixPath(path).name}")
    return StreamingResponse(
        iterate_in_threadpool(chunks()),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


def _inside_folder(path: str) -> bool:
    """Whether *path* names a file inside a run's folder on every OS: relative, with no
    `..` part and no backslash, which Windows unzip tools read as a separator."""
    parts = PurePosixPath(path).parts
    return (
        bool(parts)
        and not path.startswith("/")
        and ".." not in parts
        and "\\" not in path
    )


class _Drain(io.RawIOBase):
    """A write-only sink the archive writes into and the response takes from."""

    def __init__(self) -> None:
        """Start empty."""
        super().__init__()
        self._parts: list[bytes] = []

    def writable(self) -> bool:
        """Always: it only takes writes."""
        return True

    def write(self, data: bytes | bytearray | memoryview) -> int:  # type: ignore[override]
        """Hold *data* until the response takes it."""
        self._parts.append(bytes(data))
        return len(data)

    def take(self) -> bytes:
        """Everything written since the last take."""
        out = b"".join(self._parts)
        self._parts.clear()
        return out


def _zipped(
    members: Iterable[tuple[str, Callable[[], IO[bytes]]]], root: str
) -> Iterator[bytes]:
    """A `.zip` of *members* (a path and what opens it), each under *root*/, yielded as
    it is written; each file is copied 1 MiB at a time, never read whole."""
    sink = _Drain()
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, opened in members:
            if not _inside_folder(path):
                continue  # a name that could leave the folder when unzipped
            try:
                handle = opened()
            except NamedObjectMissing:
                continue  # removed since the listing: the rest still downloads
            with (
                contextlib.closing(handle),
                archive.open(f"{root}/{path}", "w", force_zip64=True) as member,
            ):
                while chunk := handle.read(1024 * 1024):
                    member.write(chunk)
                    if out := sink.take():
                        yield out
            if out := sink.take():
                yield out
    if out := sink.take():
        yield out


def zipped_run_files(
    files: RunFiles, folder: str, paths: list[str], root: str
) -> Iterator[bytes]:
    """A `.zip` of *paths* under *folder*, each under *root*/, streamed by `_zipped`."""
    return _zipped(
        ((path, partial(files.open_read, folder + path)) for path in paths), root
    )


@router.get(
    "/plugins/runs/{analysis_id}/archive",
    summary="Download every file a plugin run kept, as one .zip",
    response_class=StreamingResponse,
)
async def download_plugin_run_archive(
    principal: Admin, session: DbSession, files: PluginRunFiles, analysis_id: UUID
) -> StreamingResponse:
    """Admins only: the run's folder zipped as it streams; 404 until a file is kept."""
    await _plugin_run(session, analysis_id, principal)
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    folder = run_files(analysis_id)
    paths = (
        [name.removeprefix(folder) async for name in files.names(folder)]
        if files is not None
        else []
    )
    if files is None or not paths:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "nothing kept yet")
    filename = quote(f"plugin-run-{analysis_id}.zip")
    return StreamingResponse(
        iterate_in_threadpool(
            zipped_run_files(files, folder, paths, f"plugin-run-{analysis_id}")
        ),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


def _conversation_files(row: TaskQaSession) -> list[PluginConversationFile]:
    """The traces *row*'s last checkpoint kept, in the order it kept them."""
    # Review note: files are addressed by position, as on the owner's own route. Every
    # conversation in production keeps exactly one native log then its ATIF (2026-11-12,
    # 17 of 17 with files), and a download is named after the file actually served.
    return [
        PluginConversationFile(
            index=index,
            path=item["path"],
            format=item["format"],
            atif_status=item.get("atif_status"),
            size_bytes=item["size_bytes"],
        )
        for index, item in enumerate(row.artifacts)
    ]


@router.get(
    "/plugins/{name}/conversations",
    response_model=list[PluginConversationRead],
    summary="A chat plugin's recent conversations and the traces each kept",
)
async def list_plugin_conversations(
    principal: Admin,
    session: DbSession,
    name: str,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[
        str | None,
        Query(description="Cursor '<created_at>|<session_id>' from a previous page"),
    ] = None,
) -> list[PluginConversationRead]:
    """Admins only: every user's conversations with *name*, newest first, each with
    the masked native logs and ATIF files it kept; the row itself carries no message."""
    before = _parse_plugin_cursor(cursor)
    conversational_plugin(name)
    query = sa.select(TaskQaSession).where(TaskQaSession.plugin == name)
    if before is not None:
        query = query.where(
            sa.tuple_(TaskQaSession.created_at, TaskQaSession.session_id) < before
        )
    rows = await session.scalars(
        query.order_by(
            TaskQaSession.created_at.desc(), TaskQaSession.session_id.desc()
        ).limit(limit)
    )
    return [
        PluginConversationRead(
            session_id=row.session_id,
            owner_id=row.owner_id,
            status=row.status,
            agent=row.agent,
            model=row.model,
            error=row.error,
            created_at=row.created_at,
            files=_conversation_files(row),
        )
        for row in rows
    ]


async def _conversation(session: AsyncSession, session_id: UUID) -> TaskQaSession:
    """The conversation *session_id* names; 404 for a missing one."""
    row = await session.get(TaskQaSession, session_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such conversation")
    return row


@router.get(
    "/plugins/conversations/{session_id}/files/{index}",
    summary="Download one trace a conversation kept",
    response_class=StreamingResponse,
)
async def download_plugin_conversation_file(
    principal: Admin,
    session: DbSession,
    storage: Storage,
    session_id: UUID,
    index: int,
) -> StreamingResponse:
    """Admins only: the masked native log or ATIF file, streamed, never read whole."""
    # Review note: an admin reading another user's trace, prompts and answers included,
    # is the owner's decision for this release (2026-11-12): traces are how a chat
    # plugin's runs are inspected. Masking removes credentials, not what was said.
    row = await _conversation(session, session_id)
    if index < 0 or index >= len(row.artifacts):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such file")
    item = row.artifacts[index]
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    return artifact_download(storage, session_id, index, item)


@router.get(
    "/plugins/conversations/{session_id}/archive",
    summary="Download every trace a conversation kept, as one .zip",
    response_class=StreamingResponse,
)
async def download_plugin_conversation_archive(
    principal: Admin, session: DbSession, storage: Storage, session_id: UUID
) -> StreamingResponse:
    """Admins only: the kept traces zipped as they stream; 404 until one is kept."""
    row = await _conversation(session, session_id)
    items = list(row.artifacts)
    # Authorized: release the pooled connection before opening a long download.
    await session.commit()
    await session.close()
    if not items:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "nothing kept yet")
    # Review note: the reader opens lazily, so a missing or corrupt object fails inside
    # a member already begun, where nothing can be skipped; the download aborts, as the
    # owner's single-file route does. A checkpoint lists only digests it stored.
    members = (
        (
            item["path"],
            partial(
                storage.open_reader, item["digest"], expected_size=item["size_bytes"]
            ),
        )
        for item in items
    )
    filename = quote(f"conversation-{session_id}.zip")
    return StreamingResponse(
        iterate_in_threadpool(_zipped(members, f"conversation-{session_id}")),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"},
    )


def _plugin_pick(write: PluginPickWrite) -> PluginPick:
    """The pick a settings body names."""
    return PluginPick(
        agent=write.agent,
        model=write.model,
        credential_id=write.credential_id,
        agent_options=write.agent_options,
        picked_model=write.picked_model,
    )


@contextlib.contextmanager
def _plugin_save_refusals(
    *forbidden: str,
    otherwise: int = status.HTTP_422_UNPROCESSABLE_CONTENT,
    coded: bool = False,
) -> Iterator[None]:
    """Answer a refused plugin save or order: 404 for no such plugin, 403 for a
    *forbidden* code, *otherwise* for the rest; *coded* names the code in the detail."""
    try:
        yield
    except PluginRunRefused as exc:
        code = otherwise
        if exc.code == "unknown_plugin":
            code = status.HTTP_404_NOT_FOUND
        elif exc.code in forbidden:
            code = status.HTTP_403_FORBIDDEN
        detail = {"code": exc.code, "message": str(exc)} if coded else str(exc)
        raise HTTPException(status_code=code, detail=detail) from exc
    except (CredentialNotFound, CredentialForbidden) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="choose one of your own saved credentials",
        ) from exc


@router.put(
    "/plugins/mine/{name}",
    response_model=PluginSettingsRead,
    summary="Save the caller's own pick for a plugin open to everyone",
)
async def put_own_plugin_pick(
    principal: CurrentUser,
    session: DbSession,
    name: str,
    body: PluginOwnPickWrite,
) -> PluginSettingsRead:
    """Any user, on a credential of their own; refused unless the plugin is open to
    everyone."""
    with _plugin_save_refusals("off", "admins_only"):
        await save_own_pick(
            session,
            principal,
            name,
            pick=_plugin_pick(body),
            roles={role: _plugin_pick(write) for role, write in body.roles.items()},
        )
    row = await session.get(PluginSettings, name)
    return (await _plugin_cards(session, principal, [(load(name), row)]))[0]


@router.put(
    "/plugins/{name}",
    response_model=PluginSettingsRead,
    summary="Set who may launch a plugin and how its runs are made",
)
async def put_plugin_settings(
    principal: Admin,
    session: DbSession,
    services: CoreServices,
    name: str,
    body: PluginSettingsWrite,
) -> PluginSettingsRead:
    """Admins only; the credential must be the admin's own, as runs are submitted as
    its owner."""
    with _plugin_save_refusals():
        row = await save_settings(
            session,
            principal,
            name,
            launch=body.launch,
            pick=_plugin_pick(body),
            roles={role: _plugin_pick(write) for role, write in body.roles.items()},
        )
    return (await _plugin_cards(session, principal, [(load(name), row)]))[0]


#: Under uvicorn's INFO logger: the API's own root is at WARNING and would drop the line
#: that says who took which card's credential to which pull request.
_order_log = logging.getLogger("uvicorn.error.ge_api.plugin_order")


@router.post(
    "/plugins/{name}/order",
    response_model=PluginOrderRead,
    summary="Hand an external plugin's saved pick to its runner",
)
async def post_plugin_order(
    principal: Admin,
    session: DbSession,
    services: CoreServices,
    name: str,
    response: Response,
    body: PluginOrderRequest | None = None,
) -> PluginOrderRead:
    """Admins only, by session or SE key: the card's CLI, model and effort, and its
    credential as that CLI reads it; refused unless the credential is the caller's."""
    said = body or PluginOrderRequest()
    # The answer can hold a login, so nothing between the app and the runner keeps it.
    response.headers["Cache-Control"] = "no-store"
    # Every other refusal is a state an admin changes in Settings, so it answers 409.
    with _plugin_save_refusals(
        "not_yours", otherwise=status.HTTP_409_CONFLICT, coded=True
    ):
        try:
            order = await external_order(
                session,
                services.secrets,
                principal,
                name,
                gateway_base_url=credential_gateway_base_url(services),
            )
        except PluginRunRefused as exc:
            _order_log.info(
                "plugin order refused (%s): %s for %s (%r #%r)",
                exc.code,
                name,
                principal.user_id,
                said.repository,
                said.pull_request,
            )
            raise
    _order_log.info(
        "plugin order: %s on %s for %s (%r #%r)",
        name,
        order.harness,
        principal.user_id,
        said.repository,
        said.pull_request,
    )
    return PluginOrderRead(
        harness=order.harness,
        model=order.model,
        effort=order.effort,
        credential="api_key"
        if order.credential in (CredentialKind.API_KEY, CredentialKind.API_PROXY)
        else "sign_in",
        env=dict(order.env),
        files=dict(order.files),
        key_env=order.key_env,
    )
