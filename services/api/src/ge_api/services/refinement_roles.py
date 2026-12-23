"""The roles a refinement job is admitted with, and whose saved credential each one
runs on (ADR-0092)."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    PluginRunGatewayRoute,
    RefinementJobRole,
    UserCredential,
)
from ge_api.services.credentials import (
    CredentialRole,
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    select_credentials_for_job,
)
from ge_api.services.gateway_activation import PluginRunUnavailable
from ge_api.services.jobs import JobSubmissionRefused, OwnKeyCatalogRetryable
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    admit_role,
    check_pick_credential,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.models.credential import CredentialKind
from ge_core.pinned_clis import PinnedCli, pinned_cli, plugin_harnesses_for
from ge_core.run_plugins import refinement_role

logger = logging.getLogger(__name__)

#: Text Postgres can store: at least one character, and no NUL.
Text = Annotated[str, Field(pattern=r"^[^\x00]+$")]
#: A role's name, as the service calls it.
RoleName = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")]


class RefinementRefused(Exception):
    """A job, token or model access the app will not give: a code for the service, and
    why."""

    def __init__(self, code: str, message: str) -> None:
        """Keep *code* beside the sentence a person can read."""
        super().__init__(message)
        self.code = code


class RolePick(BaseModel):
    """The agent CLI and the model one role of a job runs."""

    model_config = ConfigDict(extra="forbid")

    cli: Text
    model: Text


#: Why a role gets no model access, in fixed words: the errors behind these can carry
#: the name a person gave a credential, which no answer or log line may.
_WHY = {
    "role_unknown": "this job was admitted without such a role",
    "role_taken": "this role was admitted with another CLI or model",
    "cli_not_covered": "the app cannot hand this CLI a credential",
    "no_credential": "this account has no saved credential that runs this CLI",
    "credential_ambiguous": (
        "more than one saved credential runs this CLI and none is the default"
    ),
    "proxy_not_offered": (
        "the saved credential is an API proxy, whose own key a job would hold; "
        "save an API key or a sign-in"
    ),
    "route_not_offered": "the saved credential cannot run this CLI here",
    "gateway_required": "saved API keys need the gateway, which is off here",
    "model_unavailable": "the saved credential does not serve this model",
    "credential_unusable": (
        "the credential chosen for this role was changed, removed or has expired"
    ),
    "gateway_unavailable": "the gateway has no key for this role; ask again",
    "no_sign_in": "this role was handed no sign-in that can come back",
    "sign_in_replaced": "this sign-in was replaced or removed since",
    "not_a_renewal": "the provider did not renew this sign-in for its account",
    "provider_unavailable": "the credential's provider did not answer; ask again",
}


def role_refused(code: str, role: str) -> RefinementRefused:
    """The refusal *code* for *role*, in the words kept here."""
    return RefinementRefused(code, f"{role}: {_WHY[code]}")


@contextmanager
def role_refusals(role: str) -> Iterator[None]:
    """Turn what the launch code refuses into this role's code; the error itself, which
    may name the credential, goes no further."""
    try:
        yield
        return
    except PluginRunRefused as exc:
        code = exc.code
    except OwnKeyCatalogRetryable:
        code = "provider_unavailable"
    except JobSubmissionRefused:
        code = "model_unavailable"
    except CredentialSelectionAmbiguous:
        code = "credential_ambiguous"
    except CredentialUnusable:
        code = "credential_unusable"
    except PluginRunUnavailable:
        code = "gateway_unavailable"
    except LiteLlmProxyError as exc:
        logger.warning("no gateway key for a refinement role: %s", exc)
        code = "gateway_unavailable"
    except OAuthRefreshRefused:
        code = "not_a_renewal"
    except OAuthRefreshUnavailable:
        code = "provider_unavailable"
    raise role_refused(code, role)


def covered_cli(name: str) -> PinnedCli | None:
    """The CLI called *name*, if the app knows how to hand it a credential."""
    return pinned_cli(name) if name in plugin_harnesses_for(()) else None


async def choose_credentials(
    session: AsyncSession, owner: str, roles: Mapping[str, RolePick]
) -> dict[str, UUID]:
    """Which of *owner*'s saved credentials each role runs on: the choice a launch
    makes when it names none."""
    return {
        role: await _credential_for(session, owner, role, pick.cli)
        for role, pick in roles.items()
    }


async def _credential_for(
    session: AsyncSession, owner: str, role: str, cli: str
) -> UUID:
    """The saved credential that runs *cli*, or a refusal that says why none does."""
    if covered_cli(cli) is None:
        raise role_refused("cli_not_covered", role)
    with role_refusals(role):
        chosen = await select_credentials_for_job(session, user_id=owner, agents=[cli])
        credential = chosen.get(CredentialRole.AGENT)
        if credential is None:
            raise role_refused("no_credential", role)
        if credential.kind is CredentialKind.API_PROXY:
            raise role_refused("proxy_not_offered", role)
        check_pick_credential(cli, credential)
        return credential.credential_id


async def admit_roles(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService,
    job_id: UUID,
    roles: Mapping[str, RolePick],
    chosen: Mapping[str, UUID],
) -> list[RefinementJobRole | PluginRunGatewayRoute]:
    """The rows that keep each role's choice, checked and priced now and not stored
    yet; an API key's role also has the route its gateway key is made on."""
    rows: list[RefinementJobRole | PluginRunGatewayRoute] = []
    for role, pick in roles.items():
        credential = await session.get_one(UserCredential, chosen[role])
        with role_refusals(role):
            picked, route = await admit_role(
                session,
                services,
                api,
                catalogs,
                role=refinement_role(role),
                saved=PluginPick(pick.cli, pick.model, credential.credential_id),
                credential=credential,
                run_id=job_id,
            )
        rows.append(
            RefinementJobRole(
                job_id=job_id,
                role=role,
                cli=pick.cli,
                model=pick.model,
                cli_model=picked.cli_model,
                credential_id=credential.credential_id,
            )
        )
        if route is not None:
            rows.append(route)
    return rows


__all__ = [
    "RefinementRefused",
    "RoleName",
    "RolePick",
    "Text",
    "admit_roles",
    "choose_credentials",
    "covered_cli",
    "role_refusals",
    "role_refused",
]
