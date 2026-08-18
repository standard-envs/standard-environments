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

import contextlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import UserCredential
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialHealth,
    CredentialKind,
    CredentialMaterial,
    CredentialNotMaterialisable,
    CredentialProvider,
    CredentialRole,
    conflicting_variables,
    env_for,
    health_of,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.scrubber import (
    CredentialTooShort,
    fingerprint,
    hint,
    require_credential_shape,
)

__all__ = [
    "AGENT_PROVIDER",
    "collect_orphaned_secrets",
    "SPENDLESS_AGENTS",
    "assert_usable_for_run",
    "CredentialConflict",
    "CredentialRolesConflict",
    "CredentialSelectionAmbiguous",
    "resolve_job_credentials",
    "select_credentials_for_job",
    "credential_health",
    "unusable_reason",
    "CredentialForbidden",
    "CredentialNotFound",
    "CredentialUnusable",
    "list_credentials",
    "live_secrets",
    "read_credential",
    "register_credential",
    "resolve_for_run",
    "revoke_credential",
]


#: Which provider a Harbor agent authenticates against.
#:
#: **Small and explicit, and an agent that is not here selects nothing.** The
#: full roster is 40-odd agents and deriving it from Harbor's own declarations
#: is ticket 102's job; guessing it here would be a second, drifting copy of
#: the thing 102 exists to read. What this map has to do today is let the
#: submission paths attach a credential without a human naming an id, and two
#: entries cover the agents anyone actually runs.
#:
AGENT_PROVIDER: dict[str, CredentialProvider] = {
    "claude-code": CredentialProvider.ANTHROPIC,
    "codex": CredentialProvider.OPENAI,
}

#: Harbor agents that spend nothing themselves.
#:
#: They are the *only* agents the single-credential fallback may serve, and the
#: allowlist is why. An unmapped agent -- `gemini-cli`, `aider`, anything 102
#: adds -- is one we cannot place, and handing it "the user's only credential"
#: would attach an Anthropic OAuth token to a Gemini run: the agent
#: authenticates off something else entirely while `cost_attribution` records
#: `byo_oauth`, which is wrong in the direction that decides delivery
#: eligibility. Unknown must mean platform-metered, not a guess.
#:
#: These two earn the exception because their spend is the *verifier's* -- the
#: gate's oracle rung invokes the rubric's judge -- and no agent name can
#: identify whose credential that should be.
SPENDLESS_AGENTS = frozenset({"nop", "oracle"})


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
    """Two roles need the same variable in opposite states.

    Its own class rather than a `CredentialUnusable`, because nothing is wrong
    with either credential -- each works alone. What cannot exist is the
    environment that satisfies both, and the remedy is different too: pick
    credentials whose providers differ, rather than re-registering anything.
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


async def assert_usable_for_run(
    session: AsyncSession, *, credential_id: UUID, user_id: str
) -> UserCredential:
    """Ownership and health, checked while the caller is still holding the wire.

    Deliberately does **not** touch the `SecretStore`. The two things worth
    refusing at submission time -- "that is not yours" and "that is dead" --
    are both answerable from the row, and requiring a store here would push a
    port into every submission signature for a check that does not use it.

    What it therefore does not catch is material missing behind a live row,
    which is rare, unfixable by the caller, and caught at launch by
    `resolve_for_run` anyway. Refusing early on the two common cases and late
    on the rare one is the right split; refusing late on all three is what
    makes a contributor discover a typo twenty minutes into a run.
    """
    credential = await read_credential(
        session, credential_id=credential_id, user_id=user_id
    )
    health = credential_health(credential)
    if health not in RUNNABLE_HEALTH:
        raise CredentialUnusable(unusable_reason(credential, health))
    return credential


def _refuse_conflicting_roles(
    selected: Mapping[CredentialRole, UserCredential],
) -> None:
    """Refuse an unsatisfiable pair while the caller is still on the wire.

    Probes `env_for` with a placeholder rather than the real secret: the
    conflict is a property of (provider, kind), not of the bytes, so this needs
    no secret store and can run at submit time. Discovering it at launch
    instead would cost a queued job and a nack whose message arrives after
    everyone has walked away.
    """
    materials = []
    for credential in selected.values():
        try:
            materials.append(
                env_for(credential.provider, credential.kind, "probe-not-a-secret")
            )
        except CredentialNotMaterialisable:
            continue
    contested = conflicting_variables(materials)
    if contested:
        raise CredentialRolesConflict(
            "these credentials cannot run together: "
            + ", ".join(sorted(contested))
            + " is required absent by one role and present by another. Use "
            "credentials whose providers differ, or run the judge separately."
        )


async def select_credentials_for_job(
    session: AsyncSession,
    *,
    user_id: str,
    agents: Sequence[str],
    agent_credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
) -> dict[CredentialRole, UserCredential]:
    """Which stored credentials this run should use, by role.

    **Auto-selection exists because the alternative is a vault nobody uses.** A
    contributor who has stored one subscription and submits a `claude-code` run
    should not have to paste a UUID to get the thing they registered.

    The two roles are selected on completely different evidence, and conflating
    them is what made the first version of this unable to run the corpus:

    * **agent** -- determined by the agent name (`AGENT_PROVIDER`). If the
      named agents resolve to exactly one provider, take that provider's live
      runnable credential. If every agent is in `SPENDLESS_AGENTS`, fall back
      to the user's single live credential -- that is the gate's ladder, where
      the spend is the judge's. An agent we cannot place selects nothing:
      "they only have one credential, so use it" is a guess about which
      provider an unknown agent authenticates against, and being wrong writes
      `byo_oauth` for a run that authenticated off something else.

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
    proceeds platform-metered exactly as it did before this ticket.
    """
    selected: dict[CredentialRole, UserCredential] = {}

    if judge_credential_id is not None:
        selected[CredentialRole.JUDGE] = await assert_usable_for_run(
            session, credential_id=judge_credential_id, user_id=user_id
        )
    if agent_credential_id is not None:
        selected[CredentialRole.AGENT] = await assert_usable_for_run(
            session, credential_id=agent_credential_id, user_id=user_id
        )
        # Named, so there is nothing to select and nothing that can be
        # ambiguous. Returning here is what keeps the escape hatch reachable.
        _refuse_conflicting_roles(selected)
        return selected

    live = [
        credential
        for credential in await list_credentials(session, user_id=user_id)
        if credential_health(credential) in RUNNABLE_HEALTH
    ]
    if not live:
        return selected

    providers = {AGENT_PROVIDER[agent] for agent in agents if agent in AGENT_PROVIDER}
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

    if providers:
        candidates = [c for c in available if c.provider in providers]
    elif set(agents) <= SPENDLESS_AGENTS:
        candidates = available
    else:
        return selected

    if not candidates:
        return selected
    if len(candidates) > 1:
        raise CredentialSelectionAmbiguous(
            "more than one stored credential could run this job ("
            + ", ".join(sorted(repr(c.label) for c in candidates))
            + "); name one explicitly with credential_id"
        )
    selected[CredentialRole.AGENT] = candidates[0]
    _refuse_conflicting_roles(selected)
    return selected


#: Composition order: lower composes first, so the agent's variables win a
#: collision. A role missing from this map composes before both, which is the
#: safe default -- an unfamiliar role must not silently outrank the agent.
_ROLE_COMPOSE_ORDER: dict[CredentialRole, int] = {
    CredentialRole.JUDGE: 1,
    CredentialRole.AGENT: 2,
}


async def resolve_job_credentials(
    session: AsyncSession,
    store: SecretStore,
    *,
    bindings: Mapping[CredentialRole, UUID],
    user_id: str,
    now: datetime | None = None,
) -> CredentialMaterial:
    """Every role's credential, composed into one environment for the child.

    **Order is agent-last, deliberately.** The two roles usually touch disjoint
    variables -- an Anthropic agent sets `CLAUDE_*`, a Codex judge sets
    `CODEX_*` -- but nothing guarantees that, and when they collide the agent
    is the one whose authentication the run visibly depends on. A judge that
    silently overwrote the agent's token would fail as "the model refused",
    which is the least diagnosable failure in the system.

    **A role's `unset` is never applied to another role's environment.** Each
    `unset` says "this must be absent *for me*", and there are two ways to get
    that wrong, both of which shipped. Unioning the lists and handing the union
    to the runner applies it after the merged env, which annihilated both
    credentials outright. Applying each role's `unset` in-loop instead -- the
    obvious repair -- is worse: the agent silently erases the judge's variables
    and the judge then runs on *the agent's* credential, a working run billed
    to something the submitter never named for that role. Verified against
    rewardkit's branch (agents.py:216-225): with the judge's Codex blob gone
    and the agent's `OPENAI_API_KEY` present, the judge takes `--with-api-key`.

    So composition is a plain merge with the agent last, and the composed
    `unset` is the union minus everything anything actually set. Pairs that
    genuinely cannot coexist are refused by `conflicting_variables` before we
    get here rather than resolved by whichever role happens to compose last.

    The composed `source` is the agent's when there is one and the judge's
    otherwise -- a judge-only run (the gate's oracle rung) is still BYO, and
    reporting `platform` for it would make it delivery-eligible. Judge spend
    alongside agent spend is separately attributable and is 103's, recorded as
    a known gap rather than papered over with a blend.
    """
    material = CredentialMaterial()
    # Judge first so the agent wins any collision; any other role composes
    # before both. Driven off `bindings` rather than a literal tuple, so a
    # third role is an enum member and a row -- which is what this design
    # promises and what a hardcoded pair would quietly break.
    resolved_by_role: dict[CredentialRole, CredentialMaterial] = {}
    for role in sorted(bindings, key=lambda r: _ROLE_COMPOSE_ORDER.get(r, 0)):
        resolved_by_role[role] = await resolve_for_run(
            session, store, credential_id=bindings[role], user_id=user_id, now=now
        )

    contested = conflicting_variables(resolved_by_role.values())
    if contested:
        raise CredentialRolesConflict(
            "these credentials cannot run together: "
            + ", ".join(sorted(contested))
            + " is required absent by one role and present by another. Use "
            "credentials whose providers differ, or run the judge separately."
        )

    for role, resolved in resolved_by_role.items():
        # A plain merge. The agent composed last wins a name collision; nothing
        # a role set is ever removed by another role's `unset`.
        env = {**material.env, **resolved.env}
        # The agent's tier is the reported one; any other role only fills in
        # when nothing has claimed it, so a judge-only run still reads BYO
        # rather than falling through to `unknown` and delivery-eligible.
        keep_source = (
            role is CredentialRole.AGENT or material.source is CredentialSource.UNKNOWN
        )
        material = CredentialMaterial(
            env=env,
            # Anything a role actually set is not "must be absent" any more.
            unset=(material.unset | resolved.unset) - set(env),
            source=resolved.source if keep_source else material.source,
        )
    return material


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
    try:
        await session.flush()
    except BaseException:
        # **The material must not outlive the row it was written for.** The
        # duplicate check above is a read and the unique index is the real
        # arbiter, so two concurrent registrations of the same key both reach
        # here and one loses at flush -- leaving a mode-0600 plaintext file
        # nothing references and nothing can ever reach, because `delete` is
        # only called from `revoke_credential` and revocation needs a row.
        #
        # This closes the flush window, which is the one the race actually
        # uses. It does not close a failure *after* the flush and before the
        # request-scoped commit; that residue is swept by
        # `ge-ingest credentials gc` (`collect_orphaned_secrets`), and the
        # reason it is a sweep rather than a rollback hook is in that
        # function's docstring.
        with contextlib.suppress(sa.exc.InvalidRequestError):
            session.expunge(credential)
        await store.delete(ref)
        raise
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


async def collect_orphaned_secrets(
    session: AsyncSession, store: SecretStore, root: Path, *, dry_run: bool = False
) -> list[str]:
    """Delete secret material that no `user_credentials` row references.

    **The residue this sweeps is real and the try/except in
    `register_credential` does not cover it.** That closes the *flush* window,
    which is the one a duplicate race uses; the request-scoped commit in
    `deps.get_session` is what actually persists, so any failure between flush
    and commit -- another handler raising, a rolled-back transaction, a process
    killed mid-request -- leaves a mode-0600 plaintext file nothing points at
    and nothing can ever reach, because `delete` is only called from
    `revoke_credential` and revocation needs a row.

    A sweep rather than a rollback hook, deliberately. A hook would have to fire
    inside the session's own teardown, where the connection is already
    unwinding and the store call is a second failure mode on an error path; and
    it would still miss the killed-process case, which is the one that actually
    accumulates. A sweep is idempotent, safe to run any time, and correct
    regardless of *how* the row failed to land.

    **Refuses to delete anything it cannot account for.** It reads every
    `secret_ref` in the table first and removes only files not in that set, so
    a store shared with something else, or a bug that empties the query, cannot
    turn this into a shredder. `dry_run` reports without touching.

    Returns the references it removed (or would remove) -- opaque handles,
    safe to print, which is what the CLI does.
    """
    referenced = {
        ref
        for ref in (await session.scalars(sa.select(UserCredential.secret_ref))).all()
    }
    root = Path(root)
    if not root.exists():
        return []

    orphaned = [
        f"file:{path.name}"
        for path in sorted(root.iterdir())
        if path.is_file() and f"file:{path.name}" not in referenced
    ]
    if not dry_run:
        for ref in orphaned:
            await store.delete(ref)
    return orphaned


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
    if health is CredentialHealth.UNSUPPORTED:
        return (
            f"{credential.provider.value}/{credential.kind.value} has no verified "
            "credential mapping; its subscription terms are unresearched "
            "(SPEC 5.3c), so a run under it would be a guess about someone "
            "else's licence"
        )
    return f"credential {credential.label!r} is not usable ({health.value})"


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
    health = credential_health(credential, now=moment)

    # One gate on the same derived value the settings page shows, rather than a
    # second list of conditions here. `expiring_soon` and `unknown` are
    # runnable: warning about a token that still works must not refuse a run,
    # or the warning window becomes an outage window.
    if health not in RUNNABLE_HEALTH:
        raise CredentialUnusable(unusable_reason(credential, health))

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
