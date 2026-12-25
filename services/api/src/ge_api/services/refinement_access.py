"""One model key, proxy or sign-in for each role of a running refinement job, and the
way back for a sign-in its CLI renewed (ADR-0092)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import sqlalchemy as sa
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    PluginRunGatewayRoute,
    RefinementJob,
    RefinementJobRole,
    UserCredential,
)
from ge_api.services.api_proxy import ProxyUse, proxy_address, proxy_key
from ge_api.services.credentials import (
    REFRESHABLE,
    RenewalBusy,
    claim_credential_use,
    claim_renewal,
    end_renewal,
    lock_credential_refresh,
    publish_rotated_sign_in,
    read_current_secret,
    refresh_due_sign_ins,
    renewal_left,
)
from ge_api.services.gateway_activation import (
    GatewayActivation,
    activate_gateway,
    key_is_live,
    plugin_gateway_route,
)
from ge_api.services.refinement_jobs import (
    JOB_ACCESS,
    access_ends,
    check_in_time,
    check_owner,
    connected_job,
    job_for,
)
from ge_api.services.refinement_roles import (
    RolePick,
    covered_cli,
    role_refusals,
    role_refused,
)
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.credentials.oauth_refresh import SUBSCRIPTION_REFRESH
from ge_core.models.credential import CredentialKind, agent_secret
from ge_core.pinned_clis import PinnedCli
from ge_core.plugin_exec import gateway_env, gateway_file_texts
from ge_core.ports.secrets import SecretNotFound
from ge_core.run_plugins import refinement_role


class RoleAsk(RolePick):
    """What one role of the job is about to run, as it was admitted."""

    #: How long the job may still run, which is never longer than its access lasts; a
    #: sign-in is renewed first when it ends sooner.
    run_seconds: Annotated[int, Field(gt=0, le=JOB_ACCESS // timedelta(seconds=1))]


class RoleAccess(BaseModel):
    """What the role's CLI needs to call its model, on top of its own command line."""

    #: The name the CLI asks for, which a gateway key serves alone.
    model: str
    env: dict[str, str] = Field(repr=False)
    #: Text by path in the CLI's home folder.
    files: dict[str, str] = Field(repr=False)
    #: The one of `files` the CLI may renew, which the job then sends back.
    renewable: str | None


async def role_access(
    session: AsyncSession,
    services: Services,
    catalogs: ModelCatalogService,
    job_id: UUID,
    key: str | None,
    role: str,
    asked: RoleAsk,
) -> RoleAccess:
    """The gateway key, the proxy or the sign-in *role* works with, on the credential
    chosen when the job was admitted."""
    known, _ = await connected_job(session, job_id, key)
    owner = known.round.user_id
    row = await session.get(RefinementJobRole, (job_id, role))
    if row is None:
        raise role_refused("role_unknown", role)
    if (row.cli, row.model) != (asked.cli, asked.model):
        raise role_refused("role_taken", role)
    cli = covered_cli(row.cli)
    if cli is None:
        raise role_refused("cli_not_covered", role)
    with role_refusals(role):
        credential = await session.get_one(UserCredential, row.credential_id)
        if (credential.provider, credential.kind) in REFRESHABLE:
            # The renewal takes a connection of its own; this request's goes back.
            await session.close()
            await refresh_due_sign_ins(
                session,
                services.secrets,
                {credential.credential_id: owner},
                run_seconds=asked.run_seconds,
            )
        # Read again after the calls above, under the lock that ending a job takes: none
        # gets a key once it ended or its owner's account was closed.
        job = await _locked_job(session, job_id)
        session.expire_all()
        await connected_job(session, job_id, key)
        row = await session.get_one(RefinementJobRole, (job_id, role))
        credential = await session.get_one(UserCredential, row.credential_id)
        await claim_credential_use(session, row.credential_id)
        if credential.kind is CredentialKind.API_KEY:
            return await _gateway_key(session, services, catalogs, cli, row, owner, job)
        # Review finding (a job holds a public proxy's own key), intended: every plugin
        # run does. TM-40 in the threat model says what that risks.
        if credential.kind is CredentialKind.API_PROXY:
            _, stored = await read_current_secret(session, services.secrets, credential)
            use = ProxyUse("refinement", str(job_id), (row.cli_model,))
            held = proxy_key(credential, stored, use)
            return _keyed(cli, row.cli_model, proxy_address(credential), held)
        return await _sign_in(session, services, cli, row, credential)


async def keep_sign_in(
    session: AsyncSession,
    services: Services,
    job_id: UUID,
    key: str | None,
    role: str,
    sent: str,
) -> None:
    """Have the provider renew the sign-in in *sent* again, and save its answer, never
    *sent* itself; also after finish, until the job's access would have ended."""
    row, credential = await _handed(session, job_id, key, role)
    kind = (credential.provider, credential.kind)
    credential_id, owner = credential.credential_id, credential.user_id
    take_back = SUBSCRIPTION_REFRESH[kind].take_back
    source_ref = row.secret_ref
    # `_sign_in` handed it out for that, and `_handed` refuses without one.
    assert take_back is not None and source_ref is not None
    with role_refusals(role):
        try:
            # Before the claim, whose time is for the provider and the save alone.
            saved = await services.secrets.get(source_ref)
        except SecretNotFound:
            raise role_refused("sign_in_replaced", role) from None
        # Only one renewal of a sign-in at a time, as a token spent twice can end them
        # all; the one before this may have changed what is saved.
        claim = await claim_renewal(session, credential_id)
        session.expire_all()
        row, credential = await _handed(session, job_id, key, role)
        if row.secret_ref != source_ref:  # the role was handed a newer one meanwhile
            raise role_refused("sign_in_replaced", role)
        # The claim stands from here on, and no connection is held while the provider
        # answers. If this process dies now, the claim runs out by itself.
        await session.commit()
        try:
            renewed = await take_back(saved, sent)
            if renewed is None:
                await end_renewal(session, claim)
                return
            # Every refresh's lock, before anything else is waited for: a claim that
            # runs out while this waits for the job lets nobody spend the old token.
            await lock_credential_refresh(session, credential_id)
            if not await end_renewal(session, claim):
                session.expire_all()
                # A job or sign-in that is gone for good is not called busy.
                await _handed(session, job_id, key, role)
                left = await renewal_left(session, credential_id)
                raise RenewalBusy(left or timedelta(0))
            # What changed while the provider answered decides, as for a GitHub token.
            await _locked_job(session, job_id)
            session.expire_all()
            row, credential = await _handed(session, job_id, key, role)
            await publish_rotated_sign_in(
                session,
                services.secrets,
                credential_id=credential_id,
                user_id=owner,
                source_ref=source_ref,
                blob=renewed.blob,
            )
        except Exception:
            # Nothing was saved: the next ask need not wait for the claim to run out.
            await session.rollback()
            await end_renewal(session, claim)
            await session.commit()
            raise
    # The provider's renewal ended the job's copy, so there is nothing more to take.
    row.secret_ref = None


async def _handed(
    session: AsyncSession, job_id: UUID, key: str | None, role: str
) -> tuple[RefinementJobRole, UserCredential]:
    """The role and the sign-in it may still send back, while its owner's account is
    active and the saved one is the one it was handed."""
    known = await job_for(session, job_id, key)
    check_in_time(known.job)
    await check_owner(session, known)
    row = await session.get(RefinementJobRole, (job_id, role))
    if row is None or row.secret_ref is None:
        raise role_refused("no_sign_in", role)
    credential = await session.get_one(UserCredential, row.credential_id)
    if credential.revoked_at is not None or credential.secret_ref != row.secret_ref:
        raise role_refused("sign_in_replaced", role)
    return row, credential


async def _locked_job(session: AsyncSession, job_id: UUID) -> RefinementJob:
    """The job's row, held until this request commits: `key_share` without `read` is
    FOR NO KEY UPDATE, which ending the job and another ask both wait for."""
    job = await session.scalar(
        sa.select(RefinementJob)
        .where(RefinementJob.job_id == job_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    assert job is not None  # read by the caller, and no route deletes one
    return job


async def _gateway_key(
    session: AsyncSession,
    services: Services,
    catalogs: ModelCatalogService,
    cli: PinnedCli,
    row: RefinementJobRole,
    owner: str,
    job: RefinementJob,
) -> RoleAccess:
    """The key the gateway serves this role's one model for: the live one, so a lost
    answer cuts no running CLI off, else a new one that ends with the job's access."""
    lifecycle = services.gateway_route_lifecycle
    route = await session.get(
        PluginRunGatewayRoute,
        (row.job_id, refinement_role(row.role)),
        with_for_update=True,
        populate_existing=True,
    )
    if route is None or lifecycle is None or route.ended_at is not None:
        raise role_refused("gateway_unavailable", row.role)
    if route.gateway_id == lifecycle.gateway_id and key_is_live(route):
        runtime = await lifecycle.runtime(plugin_gateway_route(route))
    else:
        runtime = await activate_gateway(
            GatewayActivation(
                lifecycle,
                services.settings.cheaperinference_byok_enabled,
                services.secrets,
                catalogs,
            ),
            session,
            route,
            payer=owner,
            lifetime=access_ends(job) - datetime.now(UTC),
        )
    return _keyed(cli, row.cli_model, runtime.base_url, runtime.key)


def _keyed(cli: PinnedCli, model: str, address: str, key: str) -> RoleAccess:
    """What *cli* needs to call *model* at *address* with *key*."""
    run = cli.run
    assert run is not None and run.api_key_env is not None
    return RoleAccess(
        model=model,
        env={
            **cli.env,
            **gateway_env(run, base_url=address, model=model),
            run.api_key_env: key,
        },
        files=gateway_file_texts(run, base_url=address, model=model),
        renewable=None,
    )


async def _sign_in(
    session: AsyncSession,
    services: Services,
    cli: PinnedCli,
    row: RefinementJobRole,
    credential: UserCredential,
) -> RoleAccess:
    """The owner's sign-in as this CLI reads it: a variable, or a file in its home."""
    ref, stored = await read_current_secret(session, services.secrets, credential)
    run = cli.run
    assert run is not None
    secret = agent_secret(run, credential.provider, credential.kind, stored)
    env = {run.signin_env: secret} if run.signin_env else {}
    files = {} if env or cli.signin_file is None else {cli.signin_file: secret}
    renewal = SUBSCRIPTION_REFRESH.get((credential.provider, credential.kind))
    comes_back = bool(files) and renewal is not None and renewal.take_back is not None
    row.secret_ref = ref if comes_back else None
    return RoleAccess(
        model=row.cli_model,
        env={**cli.env, **env},
        files=files,
        renewable=cli.signin_file if comes_back else None,
    )


__all__ = ["RoleAccess", "RoleAsk", "keep_sign_in", "role_access"]
