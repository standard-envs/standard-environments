"""Identity port.

There is no auth in the POC (SPEC D2) -- the dev implementation reads a header
and believes it. The seam exists anyway because of the specific way rl-studio
got this wrong: Clerk's user-id *format* reached a schema CHECK constraint and
17 foreign keys, which made the provider unremovable (SPEC 1.3). So `user_id`
here is an opaque internal string with no format anyone may depend on, and
provider subjects live beside it in `identities` rather than inside it.

The protocol takes headers rather than a request object on purpose: the dev
provider reads `X-Dev-User`, a real one reads `Authorization`, and the CLI path
reads an API key -- none of which the calling route should know about. Swapping
providers must not touch a single route (SPEC 7).

    DevHeaderIdentity  -> X-Dev-User / fixture principals   (POC)
    OidcIdentity       -> bearer token verification         (P3)
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field


class IdentityUnavailable(Exception):
    """Identity verification cannot decide while a dependency is unavailable."""


class ProfileUnavailable(Exception):
    """The sign-in provider gave no usable answer to a profile lookup."""


class Role(StrEnum):
    """The SPEC 6.2 identities, plus `dev`: a friend the owner lets operate GE.

    rl-studio had 7 role types across 3 scopes plus arbitrary subroles, driving
    9 parallel page trees. Everything finer-grained than these is a Capability
    instead.
    """

    CONTRIBUTOR = "contributor"
    LAB = "lab"
    DEV = "dev"
    ADMIN = "admin"


class Capability(StrEnum):
    """Grants that cut across roles.

    Reviewing is the load-bearing example (SPEC 6.2): it is earned by
    contributors through the benchmark's talent filter, so making it a role
    would resurrect the subrole system it exists to delete. Add members here
    rather than adding roles.
    """

    CAN_REVIEW = "can_review"
    CAN_CURATE_BENCHMARK = "can_curate_benchmark"  # suite composer, SPEC 8.3


class OrganizationKind(StrEnum):
    """Billing unit kind; distinct from task-publishing `orgs` (`task-orgs.md`)."""

    PERSONAL = "personal"
    SHARED = "shared"
    INTERNAL = "internal"


class OrganizationRole(StrEnum):
    """Membership role inside a billing organization; flat `owner`/`member` only."""

    OWNER = "owner"
    MEMBER = "member"


class BillingPlan(StrEnum):
    """How a billing organization pays: prepaid credit in USD; invoice comes later."""

    PREPAID = "prepaid"


#: Default display name for a user's auto-created single-user billing organization.
PERSONAL_ORGANIZATION_NAME = "Personal"
#: Display name for the singleton platform internal billing organization.
INTERNAL_ORGANIZATION_NAME = "Standard Environments"


#: The operator roles: the owner, or a dev the owner granted it to.
ADMIN_ROLES = (Role.ADMIN, Role.DEV)


def people_owner(principal: Principal) -> bool:
    """Who `require_owner` allows. The People replica key uses this same check."""
    return principal.role is Role.ADMIN


def principal_has_any_role(principal: Principal, roles: Collection[Role]) -> bool:
    """Return True when *principal* is an admin or holds one of *roles*."""
    return principal.is_admin or principal.role in roles


class Principal(BaseModel):
    """The authenticated caller.

    This is the only identity object application code sees. It carries no
    provider detail -- a route that branches on how the user authenticated is
    a route that will need rewriting when the provider changes.
    """

    user_id: str  # opaque; never parse, never constrain the format (SPEC 1.3)
    role: Role
    capabilities: frozenset[Capability] = Field(default_factory=frozenset)
    display_name: str | None = None
    profile_complete: bool = True
    #: Interactive sign-in time from the verified token (`auth_time`); never serialized.
    authenticated_at: datetime | None = Field(default=None, exclude=True)

    @property
    def is_admin(self) -> bool:
        """The operator boundary: the owner, or a dev the owner granted it to."""
        return self.role in ADMIN_ROLES

    @property
    def is_owner(self) -> bool:
        """Only the owner spends the owner's keys, invites people or changes roles."""
        return people_owner(self)

    def has(self, capability: Capability) -> bool:
        """Admins hold every capability implicitly; nobody else does."""
        return self.is_admin or capability in self.capabilities


@runtime_checkable
class PrincipalRepository(Protocol):
    """Resolve verified external identities and durable GE permissions."""

    async def resolve(
        self,
        provider: str,
        subject: str,
        *,
        email: str | None = None,
        session_id: str | None = None,
    ) -> Principal | None:
        """The account for a verified identity, if its session can still sign in."""
        ...

    async def principal_for_identity(
        self, provider: str, subject: str, *, session_id: str | None = None
    ) -> Principal | None:
        """Read the existing account if its session can still sign in."""
        ...

    async def principal_for(self, user_id: str) -> Principal | None: ...


class SignInProfile(Protocol):
    """The name and email a sign-in provider holds for one of its subjects."""

    @property
    def first_name(self) -> str | None:
        """The given name, or None when the provider has no valid one."""
        ...

    @property
    def last_name(self) -> str | None:
        """The family name, or None when the provider has no valid one."""
        ...

    @property
    def verified_email(self) -> str | None:
        """The email in the form accounts store, or None unless it is verified."""
        ...


class ProfileSource(Protocol):
    """Looks up profiles at the one sign-in provider it serves."""

    @property
    def provider(self) -> str:
        """The provider name its subjects are stored under in `identities`."""
        ...

    async def get(
        self, provider: str, subject: str, *, raise_on_error: bool = False
    ) -> SignInProfile | None:
        """The profile, or None when there is none or *provider* is another. A failed
        lookup is None too, or raises `ProfileUnavailable` with *raise_on_error*."""
        ...


@runtime_checkable
class ApiKeyAuthenticator(Protocol):
    """Resolves a presented API key string to its owning Principal (SPEC 402)."""

    async def authenticate(self, key: str) -> Principal | None: ...


@runtime_checkable
class IdentityProvider(Protocol):
    """Resolves a caller into a Principal.

    Two entry points because there are two paths into the system. `authenticate`
    serves a live request. `principal_for` serves everything without one -- a
    queued job resuming after a restart still needs the submitter's principal to
    check what it is allowed to do (SPEC 8.7).
    """

    async def authenticate(self, headers: Mapping[str, str]) -> Principal | None:
        """Return the caller, or None if the request carries no valid identity.

        Implementations decide which headers matter. Returning None means
        unauthenticated, not forbidden -- authorization is the caller's job.
        """
        ...

    async def principal_for(self, user_id: str) -> Principal | None:
        """Look up a principal by id, for work that has no request attached."""
        ...
