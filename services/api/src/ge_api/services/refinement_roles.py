"""The roles a refinement job is admitted with, and why one may not run (ADR-0092)."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import timedelta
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
    CredentialSelectionAmbiguous,
    CredentialUnusable,
    RenewalBusy,
)
from ge_api.services.gateway_activation import PluginRunUnavailable
from ge_api.services.jobs import JobSubmissionRefused, ModelListUnread
from ge_api.services.plugin_runs import (
    PluginPick,
    PluginRunRefused,
    admit_role,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.litellm_proxy import LiteLlmProxyError
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.credentials.oauth_refresh import (
    OAuthRefreshRefused,
    OAuthRefreshUnavailable,
)
from ge_core.pinned_clis import PinnedCli, pinned_cli, plugin_harnesses_for
from ge_core.ports.model_gateway import CatalogUnavailableReason
from ge_core.run_plugins import refinement_role

logger = logging.getLogger(__name__)

#: Text Postgres can store: at least one character, and no NUL.
Text = Annotated[str, Field(pattern=r"^[^\x00]+$")]
#: A role's name, as the service calls it.
RoleName = Annotated[str, Field(pattern=r"^[a-z0-9_-]+$")]


class RefinementRefused(Exception):
    """A job, token or model access the app will not give: a code for the service, and
    why."""

    def __init__(
        self, code: str, message: str, *, ask_again_in: timedelta | None = None
    ) -> None:
        """Keep *code* beside the sentence a person can read, and when to ask again."""
        super().__init__(message)
        self.code = code
        self.ask_again_in = ask_again_in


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
    "choice_removed": "the sign-in or key chosen for this role was removed",
    "choice_unusable": (
        "the sign-in or key chosen for this role has expired or cannot run its CLI"
    ),
    "proxy_not_offered": (
        "the saved credential is an API proxy, whose own key a job would hold; "
        "save an API key or a sign-in"
    ),
    "route_not_offered": "the saved credential cannot run this CLI here",
    "gateway_required": "saved API keys need the gateway, which is off here",
    "model_unavailable": "the saved credential does not serve this model",
    "credential_unusable": (
        "the credential chosen for this role was changed, removed or refused, or has "
        "expired"
    ),
    "gateway_unavailable": "the gateway has no key for this role; ask again",
    "no_sign_in": "this role was handed no sign-in that can come back",
    "sign_in_replaced": "this sign-in was replaced or removed since",
    "sign_in_busy": "this sign-in is being renewed; ask again after `Retry-After`",
    "not_a_renewal": "the provider did not renew this sign-in for its account",
    "provider_unavailable": "the credential's provider did not answer; ask again",
    "models_unread": "the saved credential's models are still being read; ask again",
}


def role_refused(
    code: str, role: str, *, ask_again_in: timedelta | None = None
) -> RefinementRefused:
    """The refusal *code* for *role*, in the words kept here."""
    return RefinementRefused(code, f"{role}: {_WHY[code]}", ask_again_in=ask_again_in)


@contextmanager
def role_refusals(role: str) -> Iterator[None]:
    """Turn what the launch code refuses into this role's code; the error itself, which
    may name the credential, goes no further."""
    try:
        yield
        return
    except RenewalBusy as exc:
        raise role_refused("sign_in_busy", role, ask_again_in=exc.left) from None
    except PluginRunRefused as exc:
        code = exc.code
    except ModelListUnread as exc:
        # Only a refused credential is a verdict. Review, shown invalid: "ask again only
        # if `retryable`": one that timed out is not, and says nothing of the model.
        if exc.reason is CatalogUnavailableReason.CREDENTIAL_UNUSABLE:
            code = "credential_unusable"
        elif exc.reason is CatalogUnavailableReason.LISTING:
            code = "models_unread"
        else:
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
                # The service sends a CLI's own name; a plugin's pick has Harbor's.
                by_id=True,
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
    "covered_cli",
    "role_refusals",
    "role_refused",
]
