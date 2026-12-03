"""Users, identities, contributors -- SPEC 7.1 category B.

Three tables rather than one, for one reason each.

`User` holds what we own: an opaque id, a role, capability flags. `Identity`
holds what a provider owns: `(user_id, provider, subject)`. Splitting them is
the entire lesson of SPEC 1.3 -- rl-studio stored the provider's subject *as*
the user id, so removing the provider meant rewriting 17 foreign keys. Here a
provider swap inserts rows into `identities` and touches nothing else.

`Contributor` is a separate record because contributor state is earned, not
declared: acceptance counts, calibration quality, benchmark inclusion. A lab
never has one. Folding those columns into `User` would make them nullable for
most rows and would tempt the reputation logic into the identity path.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from ge_core.ports.identity import (
    Capability,
    OrganizationKind,
    OrganizationRole,
    Role,
)

__all__ = [
    "Capability",
    "Contributor",
    "ContributorStatus",
    "Identity",
    "OrganizationKind",
    "OrganizationRole",
    "Role",
    "User",
]


class User(BaseModel):
    """An account.

    Role is a single column and capabilities are flags (SPEC 6.2) -- there are
    no role tables, no scopes, and no subroles to join through.
    """

    user_id: str  # opaque, provider-independent (SPEC 1.3)
    role: Role
    capabilities: frozenset[Capability] = Field(default_factory=frozenset)
    display_name: str | None = None
    email: str | None = None
    is_active: bool = True
    created_at: datetime | None = None


class Identity(BaseModel):
    """A provider's claim on a user.

    Multiple rows per user is the point: a contributor who signs in with GitHub
    today and SSO after an acquisition keeps the same `user_id`, and every
    foreign key in the system keeps pointing at the right person.
    """

    user_id: str  # -> User.user_id
    provider: str  # "dev", "github", "oidc:<issuer>" -- opaque to us
    subject: str  # the provider's own id for this person
    created_at: datetime | None = None


class ContributorStatus(StrEnum):
    """The SPEC 8.3 talent-filter path.

    `qualifying` is a real state, not a flag: a prospective contributor's first
    submission routes to a dedicated review queue, and acceptance is what flips
    them to `active`. `core` is the top slice that earns CAN_REVIEW.
    """

    QUALIFYING = "qualifying"
    ACTIVE = "active"
    CORE = "core"
    SUSPENDED = "suspended"


class Contributor(BaseModel):
    """Earned standing for a user who builds tasks.

    Reputation is stored as its inputs, not as a score. A single opaque number
    cannot be appealed, cannot be explained to the contributor whose payout it
    affects, and cannot be recomputed when the weighting changes -- and the
    weighting will change.
    """

    user_id: str  # -> User.user_id (also the primary key here)
    handle: str
    status: ContributorStatus = ContributorStatus.QUALIFYING
    accepted_task_count: int = 0
    rejected_task_count: int = 0
    benchmark_inclusion_count: int = 0
    #: Mean judge-vs-GT agreement across this contributor's accepted tasks
    #: (SPEC 5.2 item 3). Null until they have graded trials to measure.
    calibration_score: float | None = None
    domains: frozenset[str] = Field(default_factory=frozenset)
    bio: str | None = None
    created_at: datetime | None = None
