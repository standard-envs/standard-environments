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

from datetime import UTC, datetime
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_core.models.credential import (
    CredentialKind,
    CredentialMaterial,
    CredentialNotMaterialisable,
    CredentialProvider,
    env_for,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.scrubber import (
    CredentialTooShort,
    fingerprint,
    hint,
    require_credential_shape,
)

__all__ = [
    "CredentialConflict",
    "CredentialForbidden",
    "CredentialNotFound",
    "CredentialUnusable",
    "list_credentials",
    "read_credential",
    "register_credential",
    "resolve_for_run",
    "revoke_credential",
]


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


class CredentialUnusable(Exception):
    """The credential exists but cannot be used for this run.

    Revoked, expired, material missing, or a provider/kind pair we have no
    verified env mapping for. One type with a specific message rather than four
    types, because every caller does the same thing with it -- refuse the run
    and show the reason -- and the reason is what differs.
    """


async def register_credential(
    session: AsyncSession,
    store: SecretStore,
    *,
    user_id: str,
    provider: CredentialProvider,
    kind: CredentialKind,
    label: str,
    secret: str,
    salt: str,
    expires_at: datetime | None = None,
) -> UserCredential:
    """Store a credential and return its metadata row.

    The secret goes to the `SecretStore` and its reference to Postgres. The
    return value is an ORM row that has never held the plaintext, so a caller
    that serialises it wholesale still cannot leak one -- which is a better
    guarantee than a response model that remembers to exclude a field.
    """
    # First, because this refusal protects the artifacts of every future run
    # rather than this user's account. Raises `CredentialTooShort`.
    require_credential_shape(secret)

    printed = fingerprint(secret, salt=salt)
    existing = await session.scalar(
        sa.select(UserCredential).where(
            UserCredential.user_id == user_id,
            UserCredential.provider == provider,
            UserCredential.fingerprint == printed,
            UserCredential.revoked_at.is_(None),
        )
    )
    if existing is not None:
        raise CredentialConflict(
            f"this {provider.value} credential is already registered as "
            f"{existing.label!r}; revoke it first to replace it"
        )

    ref = await store.put(secret)
    credential = UserCredential(
        user_id=user_id,
        provider=provider,
        kind=kind,
        label=label,
        secret_ref=ref,
        fingerprint=printed,
        hint=hint(secret),
        expires_at=expires_at,
    )
    session.add(credential)
    await session.flush()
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


async def revoke_credential(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
) -> UserCredential:
    """Destroy the material, keep the row (D14 provenance).

    Idempotent: revoking twice returns the same row untouched, because the
    caller retrying after a timeout must not get an error for the state they
    asked for.
    """
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    if credential.revoked_at is not None:
        return credential

    await store.delete(credential.secret_ref)
    credential.revoked_at = datetime.now(UTC)
    await session.flush()
    return credential


async def resolve_for_run(
    session: AsyncSession,
    store: SecretStore,
    *,
    credential_id: UUID,
    user_id: str,
    now: datetime | None = None,
) -> CredentialMaterial:
    """A credential, turned into the environment a run needs.

    **This is the whole consumption path, and it is the only one.** Reading
    `~/.codex/auth.json` or the login keychain directly is a one-time import
    into the vault (`ge-ingest credentials import`), never a runtime fallback:
    a runner that can reach the operator's home directory produces runs whose
    recorded provenance is a guess about whose credential was on that machine.

    Every refusal is named, because they all surface to someone about to lose a
    run. An expired subscription token in particular is the one SPEC 5.3c never
    decided -- refresh is unspecified and deliberately not built (ticket 101
    spec gap 3), so this fails with a message that says what to do.
    """
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    moment = now or datetime.now(UTC)

    if credential.revoked_at is not None:
        raise CredentialUnusable(
            f"credential {credential.label!r} was revoked at "
            f"{credential.revoked_at.isoformat()}"
        )
    if credential.expires_at is not None and credential.expires_at <= moment:
        raise CredentialUnusable(
            f"credential {credential.label!r} expired at "
            f"{credential.expires_at.isoformat()}; re-register it "
            "(token refresh is not implemented -- SPEC 5.3c does not specify it)"
        )

    try:
        secret = await store.get(credential.secret_ref)
    except SecretNotFound as exc:
        raise CredentialUnusable(
            f"credential {credential.label!r} has no material behind its "
            "reference; re-register it"
        ) from exc

    try:
        material = env_for(credential.provider, credential.kind, secret)
    except CredentialNotMaterialisable as exc:
        raise CredentialUnusable(str(exc)) from exc

    credential.last_used_at = moment
    await session.flush()
    return material


async def live_secrets(
    session: AsyncSession, store: SecretStore, *, user_id: str
) -> list[str]:
    """Every live secret this user holds, for the artifact scrubber.

    The one function here that returns plaintext, named so that shows up in a
    grep. Its caller is the ingest path, which has to mask a user's credentials
    out of trial logs and trajectories -- and can only do that if it can see
    them. A secret whose material has gone missing is skipped rather than
    raising: failing an ingest because one revoked credential is unreadable
    would lose the artifacts entirely, which is strictly worse than masking one
    fewer value that is no longer valid anyway.
    """
    credentials = await list_credentials(session, user_id=user_id)
    secrets: list[str] = []
    for credential in credentials:
        try:
            secrets.append(await store.get(credential.secret_ref))
        except SecretNotFound:
            continue
    return secrets


def refusal_reason(exc: CredentialTooShort) -> str:
    """The scrubber's own words, for a 422 body.

    Passed through rather than reworded: SPEC 8.4j's reason is the useful part
    ("this would corrupt every artifact"), and a route that paraphrases it ends
    up saying "invalid credential", which teaches nobody anything.
    """
    return exc.reason
