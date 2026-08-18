"""User settings -- the credential vault over HTTP (SPEC 8.4j, R14).

Four routes and one rule that runs through all of them: **every operation is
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

**There is no route that returns a secret.** Not for the owner, not for an
admin, not behind a flag. `UserCredentialRead` has no field that could carry
one, and the only code path that resolves plaintext is `resolve_for_run`, which
belongs to the run launcher and returns an injectable `CredentialMaterial`
rather than a string. A credential that can render into a page is a credential
that ends up in a screenshot.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, status

from ge_api.db.tables import UserCredential
from ge_api.deps import CoreServices, CurrentUser, DbSession
from ge_api.schemas import UserCredentialCreate, UserCredentialRead
from ge_api.services.credentials import (
    CredentialConflict,
    CredentialForbidden,
    CredentialNotFound,
    list_credentials,
    read_credential,
    register_credential,
    revoke_credential,
)
from ge_core.models.credential import (
    CredentialNotMaterialisable,
    credential_source_for,
    env_for,
)
from ge_core.scrubber import CredentialTooShort

router = APIRouter(prefix="/settings", tags=["settings"])


def _usability(credential: UserCredential) -> tuple[bool, str | None]:
    """Whether a run may use this credential, and why not.

    Computed for the read model rather than stored, because two of the three
    answers change without anything writing to the row: a token expires by the
    clock, and a provider/kind pair becomes usable when someone verifies its
    terms and adds a mapping. A stored boolean would be stale in both
    directions.

    The reason string is rendered verbatim by the UI. That is the same contract
    102 asks for on the agent roster, and it exists because "unavailable" with
    no reason is the exact support thread this feature is meant to prevent.
    """
    if credential.revoked_at is not None:
        return False, "revoked"
    if credential.expires_at is not None:
        from datetime import UTC, datetime

        if credential.expires_at <= datetime.now(UTC):
            return False, "expired — re-register it (token refresh is not built)"
    try:
        env_for(credential.provider, credential.kind, "probe-value-not-a-secret")
    except CredentialNotMaterialisable:
        return False, (
            f"{credential.provider.value} {credential.kind.value} has no verified "
            "credential mapping — its subscription terms are unresearched"
        )
    return True, None


def _read(credential: UserCredential) -> UserCredentialRead:
    usable, reason = _usability(credential)
    return UserCredentialRead(
        credential_id=credential.credential_id,
        provider=credential.provider,
        kind=credential.kind,
        label=credential.label,
        fingerprint=credential.fingerprint,
        hint=credential.hint,
        credential_source=credential_source_for(credential.kind),
        usable=usable,
        unusable_reason=reason,
        created_at=credential.created_at,
        last_used_at=credential.last_used_at,
        expires_at=credential.expires_at,
        revoked_at=credential.revoked_at,
    )


@router.get(
    "/credentials",
    response_model=list[UserCredentialRead],
    summary="List your own stored credentials",
)
async def list_user_credentials(
    principal: CurrentUser,
    session: DbSession,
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
    return [_read(credential) for credential in credentials]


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
    try:
        credential = await register_credential(
            session,
            services.secrets,
            user_id=principal.user_id,
            provider=body.provider,
            kind=body.kind,
            label=body.label,
            secret=body.secret,
            salt=services.settings.secrets.fingerprint_salt,
            expires_at=body.expires_at,
        )
    except CredentialTooShort as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.reason
        ) from exc
    except CredentialConflict as exc:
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
            services.secrets,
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
    return _read(credential)
